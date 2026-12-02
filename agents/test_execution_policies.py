import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .automation import scheduler_round
from .execution_policies import (
    control_execution_policy, evaluate_conditions, preview_execution_policy,
    reevaluate_waiting_policy_occurrences, revalidate_policy_dispatch,
    record_local_condition_result, run_execution_policy, save_execution_policy, validate_conditions,
)
from .models import (
    AgentJob, AgentMachine, AuditEvent, AutomationOccurrence, InventorySnapshot,
    IntelligentExecutionPolicyRevision,
)


class PolicyFixture:
    def prepare_policy_fixture(self):
        self.now = timezone.now().replace(microsecond=0)
        self.user = get_user_model().objects.create_superuser('policy-operator', password='synthetic-only')
        self.endpoint, self.token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-POLICY', domain='isolated.invalid', machine_id=str(uuid.uuid4()),
            agent_version='synthetic-v2', last_seen_at=self.now)
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                         'agent_version': self.endpoint.agent_version,
                         'agent': {'capabilities': ['jobs_protocol_v2']}})

    def policy_payload(self, **changes):
        value = {
            'name': 'Synthetic diagnostic policy', 'description': 'test only',
            'action_id': 'collect_logs', 'action_version': 1, 'parameters': {'max_lines': 20},
            'endpoint_ids': [str(self.endpoint.pk)], 'trigger': 'manual',
            'timezone': 'America/Sao_Paulo', 'window_seconds': 900,
            'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 1,
            'offline_policy': 'wait', 'condition_handling': 'wait',
        }
        value.update(changes)
        return value

    def create_policy(self, **changes):
        return save_execution_policy(self.user, self.policy_payload(**changes), now=self.now)


@override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
class ExecutionPolicyTests(PolicyFixture, TestCase):
    def setUp(self):
        self.prepare_policy_fixture()

    def test_windows_update_policy_materializes_operational_job_and_reconciles_local_condition(self):
        from .models import IntelligentExecutionPolicyRevision
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'windows_update_install:1']}})
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            policy, definition, _ = save_execution_policy(self.user, self.policy_payload(
                action_id='windows_update_install', action_version=1,
                parameters={'selection_mode': 'categories', 'categories': ['security'],
                            'reboot_behavior': 'report_only'}), now=self.now)
            result = run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)[0]
            occurrence = AutomationOccurrence.objects.get(pk=result['id'])
            job = AgentJob.objects.get(pk=result['job_id'])
            self.assertEqual(job.job_type, 'operational_action')
            self.assertEqual(job.payload['policy_context']['occurrence_id'], str(occurrence.pk))
            self.assertEqual(job.payload['policy_context']['revision'], occurrence.revision)
            self.assertEqual(job.payload['parameters']['categories'], ['security'])
            condition_result = {'state': 'indeterminate', 'reason': 'local_condition_indeterminate',
                'evaluated_at': timezone.now().isoformat(), 'operator': 'all',
                'rules': [{'signal': 'inventory.disk_min_free_percent', 'state': 'indeterminate'}]}
            job.result = {'machine_id': self.endpoint.machine_id, 'output': {
                'policy_condition': condition_result, 'updates': [], 'reboot_pending': False}}
            self.assertTrue(record_local_condition_result(job, job.result))
            occurrence.refresh_from_db()
            self.assertEqual((occurrence.status, occurrence.reason), ('waiting_condition', 'local_condition_indeterminate'))
            self.assertIsNone(occurrence.job_id)
            self.assertEqual(occurrence.snapshot['local_condition_history'][-1]['job_id'], str(job.pk))

            occurrence.status = 'enqueued'
            occurrence.job = job
            occurrence.save(update_fields=['status', 'job'])
            job.result['output']['policy_condition'] = {'state': 'met', 'reason': '',
                'evaluated_at': timezone.now().isoformat(), 'operator': 'all', 'rules': []}
            job.result['output']['updates'] = [{'update_id': str(uuid.uuid4()), 'revision': 1,
                'category': 'security', 'status': 'already_current', 'hresult': ''}]
            self.assertTrue(record_local_condition_result(job, job.result))
            occurrence.refresh_from_db()
            self.assertEqual((occurrence.status, occurrence.reason), ('succeeded', ''))
            self.assertEqual(occurrence.snapshot['windows_update_result']['states'], {'already_current': 1})

            occurrence.status = 'enqueued'
            occurrence.job = job
            occurrence.save(update_fields=['status', 'job'])
            job.result['output']['selection_state'] = 'no_updates_available'
            job.result['output']['updates'] = []
            self.assertTrue(record_local_condition_result(job, job.result))
            occurrence.refresh_from_db()
            self.assertEqual((occurrence.status, occurrence.reason), ('succeeded', 'already_current'))
            self.assertEqual(occurrence.snapshot['windows_update_result']['coverage_state'], 'already_current')

    def test_windows_update_policy_failure_is_terminal_and_timeout_requires_reconciliation(self):
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'windows_update_install:1']}})
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            policy, definition, _ = save_execution_policy(self.user, self.policy_payload(
                action_id='windows_update_install', action_version=1,
                parameters={'selection_mode': 'categories', 'categories': ['security'],
                            'reboot_behavior': 'report_only'}), now=self.now)
            result = run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)[0]
            occurrence = AutomationOccurrence.objects.get(pk=result['id'])
            job = AgentJob.objects.get(pk=result['job_id'])
            job.status = AgentJob.STATUS_TIMED_OUT
            job.error_code = 'JOB_TIMEOUT'
            job.save(update_fields=['status', 'error_code'])
            from .execution_policies import record_windows_update_policy_job_failure
            self.assertTrue(record_windows_update_policy_job_failure(job))
            occurrence.refresh_from_db()
            self.assertEqual((occurrence.status, occurrence.reason),
                ('blocked', 'windows_update_result_unknown'))
            evidence = occurrence.snapshot['windows_update_result']
            self.assertEqual(evidence['status'], 'result_unknown')
            self.assertTrue(evidence['reconciliation_required'])
            self.assertEqual(evidence['error_code'], 'JOB_TIMEOUT')
            self.assertFalse(record_windows_update_policy_job_failure(job))

    def test_unreconciled_windows_update_blocks_a_later_policy_occurrence(self):
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'windows_update_install:1']}})
        AgentJob.objects.create(endpoint=self.endpoint, job_type='operational_action',
            created_by=self.user.get_username(), payload={'action_id': 'windows_update_install'},
            status=AgentJob.STATUS_TIMED_OUT, dispatched_at=self.now, started_at=self.now)
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            policy, definition, _ = save_execution_policy(self.user, self.policy_payload(
                action_id='windows_update_install', action_version=1,
                parameters={'selection_mode': 'categories', 'categories': ['security'],
                            'reboot_behavior': 'report_only'}), now=self.now)
            rows = run_execution_policy(self.user, policy.pk, definition.revision,
                                        str(uuid.uuid4()), self.now)
        occurrence = AutomationOccurrence.objects.get(pk=rows[0]['id'])
        self.assertEqual((occurrence.status, occurrence.reason),
            ('blocked', 'windows_update_result_reconciliation_required'))
        self.assertIsNone(occurrence.job_id)
        self.assertEqual(AgentJob.objects.filter(endpoint=self.endpoint,
            job_type='operational_action', payload__action_id='windows_update_install').count(), 1)

    def test_typed_conditions_reject_unknown_signals_bad_types_and_out_of_range_values(self):
        self.assertEqual(validate_conditions(None), {'operator': 'all', 'rules': []})
        self.assertEqual(validate_conditions({'operator': 'any', 'rules': [
            {'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]}),
            {'operator': 'any', 'rules': [{'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]})
        for rule in (
            {'signal': 'windows.pending_reboot', 'comparator': 'eq', 'value': True},
            {'signal': 'telemetry.cpu_percent', 'comparator': 'gte', 'value': 101},
            {'signal': 'endpoint.online', 'comparator': 'eq', 'value': 1},
        ):
            with self.subTest(rule=rule), self.assertRaisesMessage(ValueError, 'invalid_policy_conditions'):
                validate_conditions({'operator': 'all', 'rules': [rule]})

    def test_condition_evaluation_is_tristate_and_missing_data_never_authorizes(self):
        condition = {'operator': 'all', 'rules': [
            {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]}
        with mock.patch('agents.execution_policies._read_signal', return_value={
                'state': 'unknown', 'reason': 'signal_stale', 'value': None,
                'observed_at': None, 'age_seconds': None, 'source': 'synthetic'}):
            result = evaluate_conditions(self.endpoint, condition, self.now)
        self.assertEqual(result['state'], 'indeterminate')
        self.assertEqual(result['rules'][0]['state'], 'indeterminate')

    def test_stale_signal_is_indeterminate_even_if_its_value_would_match(self):
        from .execution_policies import _known, SIGNALS
        stale = _known(SIGNALS['telemetry.cpu_percent'], 1.0,
                       self.now - timedelta(minutes=16), self.now)
        self.assertEqual(stale['state'], 'indeterminate')
        self.assertEqual(stale['reason'], 'signal_stale')

    def test_continuous_v2_sample_source_is_read_with_freshness_enforced(self):
        from .execution_policies import SIGNALS, _read_signal
        from .models import EndpointPerformanceSample
        old_end = self.now - timedelta(minutes=16)
        EndpointPerformanceSample.objects.create(endpoint=self.endpoint, sample_id=uuid.uuid4(),
            schema_version=2, resolution_seconds=300, window_end_at=old_end, collected_at=old_end,
            collection_duration_ms=25, cpu_percent=12.5, memory_used_percent=40.0)
        old = _read_signal(self.endpoint, 'telemetry.cpu_percent', self.now)
        self.assertEqual((old['state'], old['reason']), ('indeterminate', 'signal_stale'))
        fresh_end = self.now - timedelta(minutes=2)
        EndpointPerformanceSample.objects.create(endpoint=self.endpoint, sample_id=uuid.uuid4(),
            schema_version=2, resolution_seconds=300, window_end_at=fresh_end, collected_at=fresh_end,
            collection_duration_ms=25, cpu_percent=12.5, memory_used_percent=40.0)
        fresh = _read_signal(self.endpoint, 'telemetry.cpu_percent', self.now)
        self.assertEqual(fresh['state'], 'known')
        self.assertEqual(fresh['value'], 12.5)
        self.assertEqual(SIGNALS['telemetry.cpu_percent']['freshness_seconds'], 900)

    def test_all_any_truth_tables_fail_closed_for_indeterminate_values(self):
        rule_a = {'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}
        rule_b = {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}
        known_true = {'state': 'known', 'value': True, 'reason': '', 'observed_at': self.now.isoformat(),
                      'age_seconds': 0, 'source': 'synthetic'}
        unknown = {'state': 'unknown', 'value': None, 'reason': 'signal_missing', 'observed_at': None,
                   'age_seconds': None, 'source': 'synthetic'}
        with mock.patch('agents.execution_policies._read_signal', side_effect=[known_true, unknown]):
            result = evaluate_conditions(self.endpoint, {'operator': 'all', 'rules': [rule_a, rule_b]}, self.now)
        self.assertEqual(result['state'], 'indeterminate')
        with mock.patch('agents.execution_policies._read_signal', side_effect=[known_true, unknown]):
            result = evaluate_conditions(self.endpoint, {'operator': 'any', 'rules': [rule_a, rule_b]}, self.now)
        self.assertEqual(result['state'], 'met')

    def test_preview_is_read_only_and_returns_condition_and_identity_reasons(self):
        payload = self.policy_payload(conditions={'operator': 'all', 'rules': [
            {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        before = (AgentJob.objects.count(), IntelligentExecutionPolicyRevision.objects.count(), AuditEvent.objects.count())
        with mock.patch('agents.execution_policies._read_signal', return_value={
                'state': 'unknown', 'reason': 'signal_stale', 'value': None,
                'observed_at': None, 'age_seconds': None, 'source': 'synthetic'}):
            result = preview_execution_policy(self.user, payload, self.now)
        self.assertTrue(result['preview_only'])
        self.assertEqual(result['summary']['waiting_condition'], 1)
        self.assertEqual(result['endpoints'][0]['condition']['state'], 'indeterminate')
        self.assertEqual(before, (AgentJob.objects.count(), IntelligentExecutionPolicyRevision.objects.count(), AuditEvent.objects.count()))

    def test_create_and_edit_preserve_immutable_revisions(self):
        policy, definition, revision_one = self.create_policy()
        updated = self.policy_payload(name='Revised diagnostic policy')
        policy, definition, revision_two = save_execution_policy(
            self.user, updated, policy_id=policy.pk, expected_revision=definition.revision, now=self.now)
        self.assertEqual((revision_one.revision, revision_two.revision), (1, 2))
        self.assertEqual(policy.revisions.count(), 2)
        self.assertEqual(revision_one.name_snapshot, 'Synthetic diagnostic policy')
        with self.assertRaisesMessage(ValueError, 'execution_policy_revision_immutable'):
            revision_one.save()
        with self.assertRaisesMessage(ValueError, 'execution_policy_revision_immutable'):
            revision_one.delete()
        self.assertEqual(AuditEvent.objects.filter(event_type__startswith='execution_policy.').count(), 2)

    def test_manual_execution_uses_existing_occurrence_and_is_idempotent_for_request_window(self):
        policy, definition, revision = self.create_policy()
        request_id = str(uuid.uuid4())
        first = run_execution_policy(self.user, policy.pk, definition.revision, request_id, self.now)
        second = run_execution_policy(self.user, policy.pk, definition.revision, request_id, self.now)
        self.assertEqual(first, second)
        self.assertEqual(AgentJob.objects.count(), 1)
        occurrence = AutomationOccurrence.objects.get()
        self.assertEqual(occurrence.snapshot['policy_revision'], revision.revision)
        self.assertEqual(occurrence.snapshot['policy_snapshot_sha256'], revision.snapshot_sha256)
        self.assertEqual(occurrence.job.job_type, 'collect_logs')
        self.assertTrue(AuditEvent.objects.filter(event_type='execution_policy.run_requested').exists())

    def test_manual_policy_has_no_scheduler_due_time_and_recurring_uses_existing_runner(self):
        policy, definition, revision = self.create_policy()
        self.assertIsNone(definition.next_due_at)
        recurring = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat())
        recurring_policy, recurring_definition, _ = save_execution_policy(self.user, recurring, now=self.now)
        self.assertIsNotNone(recurring_definition.next_due_at)
        scheduler_round(now=recurring_definition.next_due_at)
        self.assertTrue(AutomationOccurrence.objects.filter(definition=recurring_definition).exists())

    def test_indeterminate_condition_waits_then_existing_runner_rechecks_and_dispatches(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), conditions={'operator': 'all', 'rules': [
                {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        indeterminate = {'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=indeterminate):
            scheduler_round(now=due)
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        self.assertEqual(occurrence.status, 'waiting_condition')
        self.assertFalse(AgentJob.objects.exists())
        met = {'state': 'met', 'operator': 'all', 'evaluated_at': (due + timedelta(minutes=1)).isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=met):
            self.assertEqual(reevaluate_waiting_policy_occurrences(now=due + timedelta(minutes=1)), 1)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.status, 'enqueued')
        self.assertEqual(AgentJob.objects.count(), 1)

    def test_waiting_occurrence_reevaluates_its_immutable_policy_revision_after_edit(self):
        old_conditions = {'operator': 'all', 'rules': [
            {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]}
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), conditions=old_conditions)
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        indeterminate = {'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=indeterminate):
            scheduler_round(now=due)
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        self.assertEqual(occurrence.status, 'waiting_condition')

        revised_payload = self.policy_payload(
            name='Revised online policy', trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(),
            conditions={'operator': 'all', 'rules': [
                {'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]})
        save_execution_policy(self.user, revised_payload, policy_id=policy.pk,
                              expected_revision=definition.revision, now=self.now)
        with mock.patch('agents.execution_policies.evaluate_conditions', wraps=evaluate_conditions) as evaluate:
            reevaluate_waiting_policy_occurrences(now=due + timedelta(minutes=1))
        occurrence.refresh_from_db()
        self.assertEqual(evaluate.call_args.args[1], old_conditions)
        self.assertEqual(occurrence.status, 'waiting_condition')
        self.assertEqual(occurrence.revision, 1)
        self.assertEqual(AutomationOccurrence.objects.filter(definition=definition).count(), 1)
        self.assertFalse(AgentJob.objects.exists())

    def test_action_change_blocks_and_audits_pending_occurrence_without_breaking_runner(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), conditions={'operator': 'all', 'rules': [
                {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value={
                'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}):
            scheduler_round(now=due)
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        revised = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), action_id='force_inventory', parameters={})
        save_execution_policy(self.user, revised, policy_id=policy.pk,
                              expected_revision=definition.revision, now=self.now)
        occurrence.refresh_from_db()
        self.assertEqual((occurrence.status, occurrence.reason), ('blocked', 'policy_action_changed'))
        self.assertTrue(AuditEvent.objects.filter(event_type='execution_policy.occurrence_invalidated',
            metadata__occurrence_id=str(occurrence.pk), metadata__reason='policy_action_changed').exists())
        self.assertEqual(reevaluate_waiting_policy_occurrences(now=due + timedelta(minutes=1)), 0)
        self.assertFalse(AgentJob.objects.exists())

    def test_removed_endpoint_blocks_only_its_pending_occurrence(self):
        second, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-POLICY-SCOPE', domain='isolated.invalid',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now)
        InventorySnapshot.objects.create(machine=second, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': second.machine_id,
                'agent_version': second.agent_version, 'agent': {'capabilities': ['jobs_protocol_v2']}})
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), endpoint_ids=[str(self.endpoint.pk), str(second.pk)],
            conditions={'operator': 'all', 'rules': [{'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value={
                'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}):
            scheduler_round(now=due)
        removed = AutomationOccurrence.objects.get(definition=definition, endpoint=self.endpoint)
        revised = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), endpoint_ids=[str(second.pk)],
            conditions={'operator': 'all', 'rules': [{'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        save_execution_policy(self.user, revised, policy_id=policy.pk,
                              expected_revision=definition.revision, now=self.now)
        removed.refresh_from_db()
        retained = AutomationOccurrence.objects.get(definition=definition, endpoint=second)
        self.assertEqual((removed.status, removed.reason), ('blocked', 'policy_scope_changed'))
        self.assertEqual(retained.status, 'waiting_condition')

    def test_original_operator_and_window_survive_owner_and_validity_edit(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), conditions={'operator': 'all', 'rules': [
                {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        indeterminate = {'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=indeterminate):
            scheduler_round(now=due)
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        original_expiry = occurrence.expires_at
        editor = get_user_model().objects.create_superuser('policy-editor', password='synthetic-only')
        revised = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), window_seconds=120,
            conditions={'operator': 'all', 'rules': [{'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]})
        save_execution_policy(editor, revised, policy_id=policy.pk,
                              expected_revision=definition.revision, now=self.now)
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value={
                'state': 'met', 'operator': 'all', 'evaluated_at': (due + timedelta(minutes=1)).isoformat(), 'rules': []}):
            reevaluate_waiting_policy_occurrences(now=due + timedelta(minutes=1))
        occurrence.refresh_from_db()
        job = AgentJob.objects.get()
        self.assertEqual(occurrence.expires_at, original_expiry)
        self.assertEqual(occurrence.snapshot['owner_id'], self.user.pk)
        self.assertEqual(job.created_by, self.user.get_username())
        self.assertEqual(job.expires_at, original_expiry)
        self.assertEqual(job.payload, {'max_lines': 20})

    def test_condition_change_at_pull_waits_and_reuses_same_job_after_recovery(self):
        from django.urls import reverse
        policy, definition, _ = self.create_policy(conditions={'operator': 'all', 'rules': [
            {'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]})
        met = {'state': 'met', 'operator': 'all', 'evaluated_at': self.now.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=met):
            result = run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)[0]
        job = AgentJob.objects.get(pk=result['job_id'])
        false_condition = {'state': 'not_met', 'operator': 'all', 'evaluated_at': self.now.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=false_condition):
            pulled = self.client.get(reverse('agent-jobs-pull'), HTTP_AUTHORIZATION='Bearer ' + self.token,
                                     HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(pulled.json()['jobs'], [])
        occurrence = job.automation_occurrence
        occurrence.refresh_from_db(); job.refresh_from_db()
        self.assertEqual((occurrence.status, job.status), ('waiting_condition', AgentJob.STATUS_QUEUED))
        true_condition = {'state': 'met', 'operator': 'all', 'evaluated_at': (self.now + timedelta(minutes=1)).isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=true_condition):
            self.assertEqual(reevaluate_waiting_policy_occurrences(now=self.now + timedelta(minutes=1)), 1)
        occurrence.refresh_from_db(); job.refresh_from_db()
        self.assertEqual(occurrence.job_id, job.pk)
        self.assertEqual(AgentJob.objects.count(), 1)
        self.assertEqual(occurrence.status, 'enqueued')
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=true_condition):
            pulled = self.client.get(reverse('agent-jobs-pull'), HTTP_AUTHORIZATION='Bearer ' + self.token,
                                     HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual([row['id'] for row in pulled.json()['jobs']], [str(job.pk)])

    def test_ignore_condition_at_pull_cancels_queued_job_without_retry(self):
        from django.urls import reverse
        policy, definition, _ = self.create_policy(condition_handling='ignore', conditions={'operator': 'all', 'rules': [
            {'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]})
        met = {'state': 'met', 'operator': 'all', 'evaluated_at': self.now.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=met):
            result = run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)[0]
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value={
                'state': 'not_met', 'operator': 'all', 'evaluated_at': self.now.isoformat(), 'rules': []}):
            pulled = self.client.get(reverse('agent-jobs-pull'), HTTP_AUTHORIZATION='Bearer ' + self.token,
                                     HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(pulled.json()['jobs'], [])
        occurrence = AutomationOccurrence.objects.get(pk=result['id'])
        job = AgentJob.objects.get(pk=result['job_id'])
        self.assertEqual((occurrence.status, job.status, job.error_code),
                         ('skipped', AgentJob.STATUS_CANCELLED, 'POLICY_CONDITION_NOT_MET'))

    def test_pause_defers_dispatch_and_resume_delivers_same_job(self):
        from django.urls import reverse
        policy, definition, _ = self.create_policy()
        result = run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)[0]
        control_execution_policy(self.user, policy.pk, 'pause', definition.revision)
        paused = self.client.get(reverse('agent-jobs-pull'), HTTP_AUTHORIZATION='Bearer ' + self.token,
                                 HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        job = AgentJob.objects.get(pk=result['job_id'])
        self.assertEqual(paused.json()['jobs'], [])
        self.assertEqual(job.status, AgentJob.STATUS_QUEUED)
        definition.refresh_from_db()
        control_execution_policy(self.user, policy.pk, 'resume', definition.revision)
        resumed = self.client.get(reverse('agent-jobs-pull'), HTTP_AUTHORIZATION='Bearer ' + self.token,
                                  HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual([row['id'] for row in resumed.json()['jobs']], [str(job.pk)])

    def test_offline_wait_does_not_create_job_or_consume_concurrency_slot(self):
        first, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-OFFLINE', domain='isolated.invalid',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now - timedelta(hours=1))
        second, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-ONLINE', domain='isolated.invalid',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now)
        for endpoint in (first, second):
            InventorySnapshot.objects.create(machine=endpoint, collected_at=self.now, received_at=self.now,
                raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['jobs_protocol_v2']}})
        policy, definition, _ = save_execution_policy(self.user, self.policy_payload(
            trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(),
            endpoint_ids=[str(first.pk), str(second.pk)], concurrency_limit=1, offline_policy='wait'), now=self.now)
        due = definition.next_due_at
        scheduler_round(now=due)
        offline_occurrence = AutomationOccurrence.objects.get(definition=definition, endpoint=first)
        online_occurrence = AutomationOccurrence.objects.get(definition=definition, endpoint=second)
        self.assertEqual((offline_occurrence.status, offline_occurrence.reason), ('waiting_online', 'endpoint_offline'))
        self.assertEqual(online_occurrence.status, 'enqueued')
        self.assertEqual(AgentJob.objects.count(), 1)

    def test_last_recurring_occurrence_can_dispatch_after_schedule_finishes(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 15},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(),
            ends_at=(self.now + timedelta(minutes=1)).isoformat())
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        scheduler_round(now=due)
        definition.refresh_from_db()
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        job = AgentJob.objects.get()
        self.assertEqual(definition.state, 'finished')
        with mock.patch('agents.execution_policies.timezone.now', return_value=due + timedelta(seconds=1)):
            revalidate_policy_dispatch(job, occurrence)
        self.assertEqual(job.status, AgentJob.STATUS_QUEUED)

    def test_telemetry_and_inventory_require_current_endpoint_identity_evidence(self):
        from .execution_policies import _read_signal
        from .models import EndpointPerformanceSample
        heartbeat = InventorySnapshot.objects.get(machine=self.endpoint)
        heartbeat.raw_payload['machine_id'] = 'stale-other-machine'
        heartbeat.save(update_fields=['raw_payload'])
        sample_time = self.now - timedelta(minutes=1)
        EndpointPerformanceSample.objects.create(endpoint=self.endpoint, sample_id=uuid.uuid4(),
            schema_version=2, resolution_seconds=60, window_end_at=sample_time, collected_at=sample_time,
            collection_duration_ms=10, cpu_percent=10, memory_used_percent=30)
        telemetry = _read_signal(self.endpoint, 'telemetry.cpu_percent', self.now)
        self.assertEqual((telemetry['state'], telemetry['reason']), ('indeterminate', 'endpoint_identity_unconfirmed'))
        inventory = _read_signal(self.endpoint, 'inventory.disk_min_free_percent', self.now)
        self.assertEqual((inventory['state'], inventory['reason']),
                         ('indeterminate', 'endpoint_identity_unconfirmed'))

        heartbeat.raw_payload['machine_id'] = self.endpoint.machine_id
        heartbeat.save(update_fields=['raw_payload'])
        observation_time = self.now - timedelta(minutes=1)
        inventory_snapshot = InventorySnapshot.objects.create(
            machine=self.endpoint, collected_at=observation_time, received_at=self.now + timedelta(seconds=1),
            disks=[{'size_bytes': 1000, 'free_bytes': 300}],
            raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'heartbeat_inventory': {'observed_fields': ['disks']},
                'inventory_observations': {'disk': {'status': 'success'}},
            })
        disk = _read_signal(self.endpoint, 'inventory.disk_min_free_percent', self.now + timedelta(seconds=2))
        self.assertEqual((disk['state'], disk.get('value')), ('known', 30.0), disk)

        inventory_snapshot.raw_payload['machine_id'] = 'stale-other-machine'
        inventory_snapshot.save(update_fields=['raw_payload'])
        disk = _read_signal(self.endpoint, 'inventory.disk_min_free_percent', self.now + timedelta(seconds=2))
        self.assertEqual(disk['state'], 'indeterminate')
        self.assertNotEqual(disk.get('value'), 30.0)

    def test_ignore_condition_creates_audited_skipped_occurrence_without_job(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), condition_handling='ignore',
            conditions={'operator': 'all', 'rules': [
                {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        _, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        result = {'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=result):
            scheduler_round(now=due)
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        self.assertEqual((occurrence.status, occurrence.reason), ('skipped', 'condition_indeterminate'))
        self.assertFalse(AgentJob.objects.exists())
        self.assertTrue(AuditEvent.objects.filter(event_type='execution_policy.evaluated').exists())

    def test_pause_and_cancel_stop_waiting_policy_occurrences(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), conditions={'operator': 'all', 'rules': [
                {'signal': 'telemetry.cpu_percent', 'comparator': 'lt', 'value': 50}]})
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        due = definition.next_due_at
        indeterminate = {'state': 'indeterminate', 'operator': 'all', 'evaluated_at': due.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=indeterminate):
            scheduler_round(now=due)
        occurrence = AutomationOccurrence.objects.get(definition=definition)
        definition.refresh_from_db()
        control_execution_policy(self.user, policy.pk, 'pause', definition.revision)
        self.assertEqual(reevaluate_waiting_policy_occurrences(now=due + timedelta(minutes=1)), 0)
        definition.refresh_from_db()
        control_execution_policy(self.user, policy.pk, 'resume', definition.revision)
        definition.refresh_from_db()
        control_execution_policy(self.user, policy.pk, 'cancel', definition.revision)
        occurrence.refresh_from_db()
        self.assertEqual((occurrence.status, occurrence.reason), ('cancelled', 'definition_cancelled'))
        self.assertFalse(reevaluate_waiting_policy_occurrences(now=due + timedelta(minutes=2)))

    def test_concurrency_limit_holds_extra_occurrences_until_capacity_is_free(self):
        second, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-POLICY-2', domain='isolated.invalid',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now)
        InventorySnapshot.objects.create(machine=second, collected_at=self.now, raw_payload={
            'snapshot_source': 'heartbeat', 'machine_id': second.machine_id, 'agent_version': second.agent_version,
            'agent': {'capabilities': ['jobs_protocol_v2']}})
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'interval', 'minutes': 30},
            starts_at=(self.now + timedelta(minutes=1)).isoformat(), endpoint_ids=[str(self.endpoint.pk), str(second.pk)],
            concurrency_limit=1)
        _, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        scheduler_round(now=definition.next_due_at)
        self.assertEqual(AgentJob.objects.count(), 1)
        self.assertEqual(AutomationOccurrence.objects.filter(definition=definition, status='waiting_condition').count(), 1)

    def test_dispatch_revalidates_policy_state_revision_and_conditions(self):
        policy, definition, _ = self.create_policy()
        row = run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)[0]
        job = AgentJob.objects.get(pk=row['job_id'])
        occurrence = job.automation_occurrence
        false_condition = {'state': 'not_met', 'operator': 'all', 'evaluated_at': self.now.isoformat(), 'rules': []}
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value=false_condition):
            from .execution_policies import AutomationDispatchDeferred
            with self.assertRaisesMessage(AutomationDispatchDeferred, 'execution_policy_condition_changed'):
                revalidate_policy_dispatch(job, occurrence)
        occurrence.refresh_from_db()
        self.assertEqual(occurrence.status, 'waiting_condition')
        self.assertEqual(AgentJob.objects.count(), 1)
        control_execution_policy(self.user, policy.pk, 'pause', definition.revision)
        with self.assertRaises(AutomationDispatchDeferred):
            revalidate_policy_dispatch(job, occurrence)

    def test_non_technical_user_without_rbac_cannot_read_or_preview_policy_catalog(self):
        from django.urls import reverse
        ordinary = get_user_model().objects.create_user('ordinary-policy-user', password='synthetic-only')
        self.client.force_login(ordinary)
        self.assertIn(self.client.get(reverse('job-intelligent-policy-signals')).status_code, (302, 403))
        response = self.client.post(reverse('job-intelligent-policy-preview'), data='{}', content_type='application/json')
        self.assertIn(response.status_code, (302, 403))
        with self.assertRaises(PermissionError):
            preview_execution_policy(ordinary, self.policy_payload(), self.now)

    def test_manual_run_rejects_recurring_revision_and_stale_revision(self):
        payload = self.policy_payload(trigger='recurring', schedule={'kind': 'daily'},
            starts_at=(self.now + timedelta(minutes=1)).isoformat())
        policy, definition, _ = save_execution_policy(self.user, payload, now=self.now)
        with self.assertRaisesMessage(ValueError, 'manual_trigger_not_allowed'):
            run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)
        with self.assertRaisesMessage(ValueError, 'revision_conflict'):
            run_execution_policy(self.user, policy.pk, definition.revision + 1, str(uuid.uuid4()), self.now)

    def test_pause_blocks_manual_runs_and_resume_keeps_manual_policy_out_of_scheduler(self):
        from .execution_policies import control_execution_policy
        policy, definition, _ = self.create_policy()
        control_execution_policy(self.user, policy.pk, 'pause', definition.revision)
        with self.assertRaisesMessage(ValueError, 'policy_not_active'):
            run_execution_policy(self.user, policy.pk, definition.revision, str(uuid.uuid4()), self.now)
        definition.refresh_from_db()
        control_execution_policy(self.user, policy.pk, 'resume', definition.revision)
        definition.refresh_from_db()
        self.assertEqual(definition.state, 'active')
        self.assertIsNone(definition.next_due_at)
        self.assertFalse(AutomationOccurrence.objects.exists())

    def test_policy_api_keeps_legacy_automations_separate_and_paginates_history(self):
        from django.urls import reverse
        self.client.force_login(self.user)
        response = self.client.get(reverse('job-intelligent-policy-signals'))
        self.assertEqual(response.status_code, 200)
        self.assertIn('telemetry.cpu_percent', [row['id'] for row in response.json()['signals']])
        response = self.client.post(reverse('job-intelligent-policy-preview'),
            data=__import__('json').dumps({'action': 'preview', 'policy': self.policy_payload()}),
            content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['preview_only'])
        self.assertEqual(IntelligentExecutionPolicyRevision.objects.count(), 0)
        create = self.client.post(reverse('job-intelligent-policies'),
            data=__import__('json').dumps(self.policy_payload()), content_type='application/json')
        self.assertEqual(create.status_code, 201, create.content)
        policy_id = create.json()['policy']['id']
        detail = self.client.get(reverse('job-intelligent-policy-detail', args=[policy_id]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['policies'][0]['revision'], 1)
        legacy_update = self.client.post(reverse('job-automation-detail', args=[create.json()['policy']['definition_id']]),
            data=__import__('json').dumps(self.policy_payload(name='Legacy route must not edit policy')),
            content_type='application/json')
        self.assertEqual(legacy_update.status_code, 404)
        self.assertEqual(IntelligentExecutionPolicyRevision.objects.get(policy_id=policy_id).name_snapshot,
                         self.policy_payload()['name'])


@skipUnless(connection.vendor == 'postgresql', 'PostgreSQL transaction locking is required')
@override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
class ExecutionPolicyPostgresConcurrencyTests(PolicyFixture, TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.prepare_policy_fixture()
        self.policy, self.definition, _ = self.create_policy()

    def test_concurrent_duplicate_manual_request_creates_one_occurrence_and_job(self):
        request_id = str(uuid.uuid4())

        def invoke():
            close_old_connections()
            try:
                user = get_user_model().objects.get(pk=self.user.pk)
                policy = type(self.policy).objects.get(pk=self.policy.pk)
                definition = policy.automation_definition
                return run_execution_policy(user, policy.pk, definition.revision, request_id)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(lambda _: invoke(), range(2)))
        self.assertEqual(outcomes[0], outcomes[1])
        self.assertEqual(AutomationOccurrence.objects.filter(definition=self.definition).count(), 1)
        self.assertEqual(AgentJob.objects.count(), 1)
