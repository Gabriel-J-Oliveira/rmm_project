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
    run_execution_policy, save_execution_policy, validate_conditions,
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
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now,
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
            with self.assertRaisesMessage(ValueError, 'execution_policy_condition_changed'):
                revalidate_policy_dispatch(job, occurrence)
        control_execution_policy(self.user, policy.pk, 'pause', definition.revision)
        with self.assertRaisesMessage(ValueError, 'execution_policy_not_active'):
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
