import io
import json
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.test.utils import CaptureQueriesContext

from . import test_rollout_planning as fixtures
from .fleet_policy import PolicyContractError
from .lifecycle_jobs import active_lifecycle_job, agent_job_parameters, lock_lifecycle_endpoint
from .models import AgentJob, AgentMachine, AgentRelease, AgentRolloutTarget, AuditEvent
from .rollout_campaigns import create_agent_rollout_campaign_from_preview, transition_campaign, transition_wave
from .rollout_dispatch import dispatch_rollout_campaign
from .rollout_planning import build_rollout_dispatch_plan
from .services import AgentUpdateDecision, build_agent_rollout_preview, build_update_agent_job_payload, change_agent_release_rollout, evaluate_agent_update_eligibility


@override_settings(NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED=True, NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED=True)
class RolloutDispatchTests(TestCase):
    def setUp(self):
        fixtures.DispatchPlanningTests.setUp(self)

    def add_endpoints(self):
        AgentMachine.objects.bulk_create([AgentMachine(hostname=f'SYNTHETIC-{i}', machine_id=str(uuid.uuid4()),
            agent_token_hash=f'synthetic-{i}', agent_version=self.machine.agent_version,
            updater_version=self.machine.updater_version, update_channel=self.machine.update_channel,
            update_policy=self.machine.update_policy, auto_update_enabled=True, agent_lifecycle_status='installed',
            status='online', last_seen_at=self.now) for i in range(249)])

    def create(self, **options):
        c = fixtures.DispatchPlanningTests.create(self, **options)
        transition_wave(c.waves.first(), 'running', self.actor, 'Synthetic execution approval', now=self.now)
        return c

    def dispatch(self, c):
        return dispatch_rollout_campaign(c, now=self.now)

    def test_payload_atomic_link_and_idempotence(self):
        c = self.create()
        result = self.dispatch(c)
        self.assertEqual(result['created_count'], 1)
        target = c.targets.get()
        job = target.agent_job
        self.assertEqual((target.state, target.started_at, target.completed_at), ('queued', self.now, None))
        self.assertEqual((job.endpoint_id, job.agent_release_id, job.job_type, job.status),
                         (target.endpoint_id, c.release_id, 'update_agent', 'queued'))
        self.assertEqual((job.correlation_id, job.created_by, job.timeout_seconds, job.attempt),
                         (str(target.pk), 'rollout_orchestrator', 900, 1))
        expected = build_update_agent_job_payload(target.endpoint,
            AgentUpdateDecision(True, 'eligible_for_dispatch', target.endpoint, release=self.release,
                                channel=self.release.channel), source='rollout_campaign')
        expected.pop('policy_channel')
        self.assertEqual(agent_job_parameters(job), expected)
        self.assertEqual(job.payload['rollout_metadata']['target_id'], str(target.pk))
        self.assertEqual(job.payload['rollout_metadata']['cohort_hash'], c.cohort_hash)
        self.assertEqual(self.dispatch(c)['created_count'], 0)
        self.assertEqual(build_rollout_dispatch_plan(c, now=self.now)['targets'][0]['reason_code'], 'target_already_dispatched')
        AgentJob.objects.filter(pk=job.pk).update(status='completed')
        self.assertEqual(self.dispatch(c)['created_count'], 0)
        target.refresh_from_db()
        self.assertEqual(target.state, 'queued')  # No reconcile in 6C.3.

    def test_four_flag_combinations(self):
        c = self.create()
        for orchestrator, automatic in [(False, False), (True, False), (False, True)]:
            with override_settings(NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED=orchestrator, NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED=automatic):
                with self.assertRaisesMessage(PolicyContractError, 'rollout_orchestrator_disabled'):
                    self.dispatch(c)
                self.assertFalse(AgentJob.objects.exists())
        self.assertEqual(self.dispatch(c)['created_count'], 1)

    def test_running_wave_required(self):
        c = fixtures.DispatchPlanningTests.create(self)
        with self.assertRaisesMessage(PolicyContractError, 'wave_not_running'):
            self.dispatch(c)
        self.assertFalse(AgentJob.objects.exists())

    def test_revalidates_current_state(self):
        c = self.create()
        self.assertEqual(build_rollout_dispatch_plan(c, now=self.now)['dispatchable_count'], 1)
        AgentMachine.objects.filter(pk=self.machine.pk).update(update_paused=True)
        result = self.dispatch(c)
        self.assertEqual(result['created_count'], 0)
        self.assertEqual(result['plan']['targets'][0]['reason_code'], 'endpoint_paused')

    def test_paused_release_never_dispatches_frozen_target(self):
        self.release.status = 'paused'
        self.release.rollout_paused = True
        self.release.rollout_percentage = 0
        self.release.save(update_fields=['status', 'rollout_paused', 'rollout_percentage'])
        preview = build_agent_rollout_preview(self.release, now=self.now)
        campaign = create_agent_rollout_campaign_from_preview(self.release, {
            'cohort_schema': 1, 'expected_cohort_hash': preview['cohort_hash'],
            'wave_plan': [{'remaining': True}], 'reason': 'Synthetic paused dispatch guard',
        }, self.actor, now=self.now)
        transition_campaign(campaign, 'running', self.actor, 'Synthetic start', now=self.now)
        wave = transition_wave(campaign.waves.get(), 'ready', self.actor, 'Synthetic prepare', now=self.now)
        transition_wave(wave, 'running', self.actor, 'Synthetic wave start', now=self.now)

        result = self.dispatch(campaign)

        self.assertEqual(result['created_count'], 0)
        self.assertEqual(result['plan']['targets'][0]['reason_code'], 'release_paused')
        self.assertFalse(AgentJob.objects.exists())

    def test_selection_delivery_and_campaign_dispatch_choreography(self):
        self.release.status = 'paused'
        self.release.rollout_paused = True
        self.release.rollout_percentage = 0
        self.release.save(update_fields=['status', 'rollout_paused', 'rollout_percentage'])
        preview = build_agent_rollout_preview(self.release, now=self.now)
        campaign = create_agent_rollout_campaign_from_preview(self.release, {
            'cohort_schema': 1, 'expected_cohort_hash': preview['cohort_hash'],
            'wave_plan': [{'remaining': True}], 'reason': 'Synthetic selection delivery choreography',
        }, self.actor, now=self.now)
        self.assertEqual(preview['eligible_count'], 1)
        self.assertFalse(AgentJob.objects.exists())

        self.release.status = 'published'
        self.release.rollout_paused = False
        self.release.save(update_fields=['status', 'rollout_paused'])
        self.machine.set_agent_token('synthetic-choreography-token')
        self.machine.save(update_fields=['agent_token_hash'])
        response = Client(HTTP_AUTHORIZATION='Bearer synthetic-choreography-token').get('/api/agent/update-policy/')
        self.assertEqual((response.status_code, response.json()['reason_code']), (200, 'rollout_not_selected'))
        self.assertFalse(AgentJob.objects.exists())

        transition_campaign(campaign, 'running', self.actor, 'Synthetic start', now=self.now)
        wave = transition_wave(campaign.waves.get(), 'ready', self.actor, 'Synthetic prepare', now=self.now)
        transition_wave(wave, 'running', self.actor, 'Synthetic wave start', now=self.now)
        self.assertEqual(build_rollout_dispatch_plan(campaign, now=self.now)['dispatchable_count'], 1)
        result = self.dispatch(campaign)

        self.assertEqual(result['created_count'], 1)
        job = AgentJob.objects.get()
        self.assertEqual(job.payload['source'], 'rollout_campaign')
        self.assertEqual(job.correlation_id, str(campaign.targets.get().pk))
        self.assertFalse(AgentJob.objects.filter(created_by='update_policy').exists())

    def test_failures_roll_back_job_link_and_audit(self):
        c = self.create()
        before = AuditEvent.objects.count()
        for operation in ('jobs', 'targets', 'audit'):
            manager = {'jobs': AgentJob.objects, 'targets': AgentRolloutTarget.objects, 'audit': AuditEvent.objects}[operation]
            method = {'jobs': 'bulk_create', 'targets': 'bulk_update', 'audit': 'create'}[operation]
            with patch.object(manager, method, side_effect=RuntimeError('synthetic failure')):
                with self.assertRaisesMessage(RuntimeError, 'synthetic failure'):
                    self.dispatch(c)
            target = c.targets.get()
            self.assertEqual((target.state, target.agent_job_id, target.started_at), ('eligible', None, None))
            self.assertFalse(AgentJob.objects.exists())
            self.assertEqual(AuditEvent.objects.count(), before)

    def test_runtime_guards_and_terminal_planner(self):
        c = self.create()
        self.dispatch(c)
        target = c.targets.get()
        for changes in ({'state': 'eligible', 'agent_job': None, 'started_at': None},
                        {'endpoint_hostname_snapshot': 'changed'}, {'agent_job_id': None},
                        {'wave_id': None}, {'endpoint_id': None}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                AgentRolloutTarget.objects.filter(pk=target.pk).update(**changes)
        AgentRolloutTarget.objects.filter(pk=target.pk).update(state='succeeded', completed_at=self.now)
        self.assertEqual(build_rollout_dispatch_plan(c, now=self.now)['targets'][0]['reason_code'], 'target_runtime_terminal')
        with self.assertRaises(IntegrityError), transaction.atomic():
            AgentRolloutTarget.objects.filter(pk=target.pk).update(state='running', completed_at=None)

    def test_command_requires_explicit_execute_and_campaign(self):
        c = self.create()
        with self.assertRaisesMessage(CommandError, 'EXPLICIT_CAMPAIGN_REQUIRED'):
            call_command('process_agent_rollouts', execute=True)
        with self.assertRaisesMessage(CommandError, 'ROLLOUT_MODE_CONFLICT'):
            call_command('process_agent_rollouts', execute=True, plan_only=True, campaign=str(c.pk))
        output = io.StringIO()
        with patch('agents.management.commands.process_agent_rollouts.timezone.now', return_value=self.now):
            call_command('process_agent_rollouts', execute=True, campaign=str(c.pk), stdout=output)
        self.assertEqual(json.loads(output.getvalue())['created_count'], 1)

    def test_250_targets_capacity_queries_and_next_wave(self):
        self.add_endpoints()
        c = self.create(concurrency_limit=3, wave_plan=[{'count': 5}, {'remaining': True}])
        for target in c.waves.first().targets.order_by('pk')[:2]:
            AgentJob.objects.create(endpoint_id=target.endpoint_id, job_type='repair_agent', payload={})
        with CaptureQueriesContext(connection) as queries:
            result = self.dispatch(c)
        self.assertEqual(result['created_count'], 1)
        self.assertEqual(self.dispatch(c)['created_count'], 0)
        self.assertEqual(AgentJob.objects.count(), 3)
        self.assertFalse(c.waves.last().targets.exclude(state='eligible').exists())
        self.assertLess(len(queries), 40)
        print(f'Synthetic campaign dispatch: 250 targets, queries={len(queries)}, total lifecycle jobs=3')

    def test_historical_duplicate_jobs_remain_intact(self):
        c = self.create()
        for _ in range(2):
            AgentJob.objects.create(endpoint=self.machine, job_type='update_agent', status='sent', payload={})
        before = list(AgentJob.objects.values())
        self.assertEqual(self.dispatch(c)['created_count'], 0)
        self.assertEqual(before, list(AgentJob.objects.values()))

    def test_pull_strips_backend_metadata_but_preserves_update_contract(self):
        from .models import hash_agent_token
        c = self.create()
        self.dispatch(c)
        AgentMachine.objects.filter(pk=self.machine.pk).update(agent_token_hash=hash_agent_token('synthetic-dispatch-auth'))
        with patch('agents.views.timezone.now', return_value=self.now):
            response = self.client.get('/api/agent/jobs/pull/', HTTP_AUTHORIZATION='Bearer synthetic-dispatch-auth')
        self.assertEqual(response.status_code, 200)
        item = response.json()['jobs'][0]
        job = AgentJob.objects.get(pk=item['id'])
        self.assertEqual(item['parameters'], agent_job_parameters(job))
        self.assertNotIn('rollout_metadata', item['payload'])
        self.assertEqual(job.status, 'sent')
        self.assertIn('rollout_metadata', job.payload)

    def test_pull_rejects_campaign_job_after_release_pause(self):
        c = self.create()
        self.dispatch(c)
        target = c.targets.get()
        job = target.agent_job
        self.machine.set_agent_token('synthetic-campaign-pull-token')
        self.machine.save(update_fields=['agent_token_hash'])
        change_agent_release_rollout(
            self.release, self.actor, 100, paused=True, reason='Pause before agent pull',
        )

        with patch('agents.views.timezone.now', return_value=self.now):
            response = Client(HTTP_AUTHORIZATION='Bearer synthetic-campaign-pull-token').get('/api/agent/jobs/pull/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['jobs'], [])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(job.error_code, 'UPDATE_DISPATCH_REVALIDATION_FAILED')
        target.refresh_from_db()
        self.assertEqual((target.state, target.completed_at is not None), ('cancelled', True))
        audit = AuditEvent.objects.get(event_type='agent.update_dispatch_blocked')
        self.assertEqual(audit.metadata['reason_code'], 'release_paused')
        self.assertEqual(audit.metadata['target_id'], str(target.pk))

    def test_explicit_manual_release_with_zero_rollout_is_delivered(self):
        from django.contrib.auth.models import Permission
        release = self.release
        release.rollout_percentage = 0
        release.save(update_fields=['rollout_percentage'])
        self.actor.user_permissions.add(Permission.objects.get(content_type__app_label='agents',
            codename='use_homologated_operations'))
        decision = evaluate_agent_update_eligibility(
            self.machine, manual=True, explicit_release=release, manual_operator_authorized=True,
        )
        self.assertTrue(decision.eligible, decision.reason_code)
        job = AgentJob.objects.create(
            endpoint=self.machine, agent_release=release, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_QUEUED,
            created_by=self.actor.get_username(),
            payload=build_update_agent_job_payload(
                self.machine, decision, source='manual_panel', manual_explicit=True,
            ),
        )
        self.machine.set_agent_token('synthetic-manual-zero-rollout-token')
        self.machine.save(update_fields=['agent_token_hash'])

        response = Client(HTTP_AUTHORIZATION='Bearer synthetic-manual-zero-rollout-token').get(
            '/api/agent/jobs/pull/',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()['jobs']], [str(job.pk)])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
@override_settings(NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED=True, NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED=True)
class PostgreSQLDispatchTests(TransactionTestCase):
    setUp = RolloutDispatchTests.setUp
    create = RolloutDispatchTests.create
    dispatch = RolloutDispatchTests.dispatch
    add_endpoints = RolloutDispatchTests.add_endpoints

    def test_concurrent_dispatch_repeated_and_restart(self):
        self.add_endpoints()
        c = self.create(concurrency_limit=3)
        for _ in range(3):
            barrier = threading.Barrier(2)
            def run():
                connections.close_all()
                try:
                    barrier.wait(timeout=10)
                    return dispatch_rollout_campaign(c.pk, now=self.now)['created_count']
                finally:
                    connections.close_all()
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _: run(), range(2)))
            self.assertLessEqual(sum(results), 3)
            self.assertEqual(AgentJob.objects.count(), 3)
        connections.close_all()
        self.assertEqual(self.dispatch(c)['created_count'], 0)
        self.assertEqual(c.targets.filter(state='queued', agent_job__isnull=False).count(), 3)

    def test_legacy_get_concurrent_with_campaign_dispatch_creates_only_campaign_job(self):
        c = self.create()
        self.release.rollout_percentage = 0
        self.release.save(update_fields=['rollout_percentage'])
        self.machine.set_agent_token('synthetic-concurrent-policy-token')
        self.machine.save(update_fields=['agent_token_hash'])
        barrier = threading.Barrier(2)

        def legacy_get():
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                response = Client(HTTP_AUTHORIZATION='Bearer synthetic-concurrent-policy-token').get('/api/agent/update-policy/')
                return response.status_code, response.json()['reason_code']
            finally:
                connections.close_all()

        def campaign_dispatch():
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                return dispatch_rollout_campaign(c.pk, now=self.now)['created_count']
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            get_future = pool.submit(legacy_get)
            dispatch_future = pool.submit(campaign_dispatch)
            self.assertEqual(get_future.result(timeout=20), (200, 'rollout_not_selected'))
            self.assertEqual(dispatch_future.result(timeout=20), 1)

        jobs = list(AgentJob.objects.all())
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].payload['source'], 'rollout_campaign')
        self.assertEqual(jobs[0].correlation_id, str(c.targets.get().pk))

    def test_manual_writer_and_campaign_both_lock_orders(self):
        from dashboard.views import endpoint_job_create
        c = self.create()
        for manual_first in (True, False):
            acquired, release = threading.Event(), threading.Event()
            def manual():
                connections.close_all()
                try:
                    with transaction.atomic():
                        endpoint = lock_lifecycle_endpoint(self.machine.pk)
                        if manual_first:
                            acquired.set()
                            release.wait(timeout=10)
                        request = RequestFactory().post('/synthetic-job/', {'job_type': 'update_agent', 'release_id': str(self.release.pk)})
                        request.user = self.actor
                        response = endpoint_job_create(request, endpoint.pk)
                        return response.status_code
                finally:
                    connections.close_all()
            if manual_first:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(manual)
                    self.assertTrue(acquired.wait(timeout=10))
                    second = pool.submit(dispatch_rollout_campaign, c.pk, now=self.now)
                    time.sleep(0.1)
                    self.assertFalse(second.done())
                    release.set()
                    self.assertEqual(first.result(timeout=20), 201)
                    self.assertEqual(second.result(timeout=20)['created_count'], 0)
                AgentJob.objects.all().delete()
            else:
                original = AuditEvent.objects.create
                def hold_audit(**kwargs):
                    if kwargs.get('event_type') == 'rollout.dispatch_created':
                        acquired.set()
                        release.wait(timeout=10)
                    return original(**kwargs)
                with patch.object(AuditEvent.objects, 'create', side_effect=hold_audit), ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(dispatch_rollout_campaign, c.pk, now=self.now)
                    self.assertTrue(acquired.wait(timeout=10))
                    second = pool.submit(manual)
                    time.sleep(0.1)
                    self.assertFalse(second.done())
                    release.set()
                    self.assertEqual(first.result(timeout=20)['created_count'], 1)
                    self.assertEqual(second.result(timeout=20), 409)
            self.assertEqual(AgentJob.objects.count(), 0 if manual_first else 1)

    def test_pull_skips_locked_release_then_rejects_after_pause_commit(self):
        from .services import change_agent_release_rollout
        c = self.create()
        self.dispatch(c)
        job = c.targets.get().agent_job
        self.machine.set_agent_token('synthetic-pause-race-token')
        self.machine.save(update_fields=['agent_token_hash'])
        paused, allow_commit, pull_started = threading.Event(), threading.Event(), threading.Event()

        def pause_in_transaction():
            connections.close_all()
            try:
                with transaction.atomic():
                    release = AgentRelease.objects.select_for_update().get(pk=self.release.pk)
                    change_agent_release_rollout(release, self.actor, 100, paused=True,
                                                 reason='Concurrent pause before pull')
                    paused.set()
                    if not allow_commit.wait(timeout=10):
                        raise TimeoutError('pause transaction release gate timed out')
            finally:
                connections.close_all()

        def pull():
            connections.close_all()
            try:
                paused.wait(timeout=10)
                pull_started.set()
                with patch('agents.views.timezone.now', return_value=self.now):
                    response = Client(HTTP_AUTHORIZATION='Bearer synthetic-pause-race-token').get('/api/agent/jobs/pull/')
                return response.status_code, response.json()['jobs']
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            pause_future = pool.submit(pause_in_transaction)
            self.assertTrue(paused.wait(timeout=10))
            pull_future = pool.submit(pull)
            self.assertTrue(pull_started.wait(timeout=10))
            self.assertEqual(pull_future.result(timeout=20), (200, []))
            allow_commit.set()
            pause_future.result(timeout=20)

        with patch('agents.views.timezone.now', return_value=self.now):
            response = Client(HTTP_AUTHORIZATION='Bearer synthetic-pause-race-token').get('/api/agent/jobs/pull/')
        self.assertEqual((response.status_code, response.json()['jobs']), (200, []))

        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(job.error_code, 'UPDATE_DISPATCH_REVALIDATION_FAILED')
        self.assertEqual(AuditEvent.objects.get(event_type='agent.update_dispatch_blocked').metadata['reason_code'], 'release_paused')

    def test_migration_reverse_before_and_after_dispatch(self):
        latest_targets = MigrationExecutor(connection).loader.graph.leaf_nodes()
        def restore_schema():
            MigrationExecutor(connection).migrate(latest_targets)
            self.assertIn('agents_telemetrylivesession', connection.introspection.table_names())
        self.addCleanup(restore_schema)
        c = self.create()
        before = list(AgentMachine.objects.values())
        MigrationExecutor(connection).migrate([('agents', '0031_agentrolloutcampaign_agentrolloutwave_and_more')])
        MigrationExecutor(connection).migrate([('agents', '0032_rollout_target_execution')])
        MigrationExecutor(connection).migrate([('agents', '0033_agentrolloutcampaign_auto_pause_policy_and_more')])
        self.assertEqual(before, list(AgentMachine.objects.values()))
        self.dispatch(c)
        with self.assertRaisesMessage(RuntimeError, 'ROLLBACK_UNSAFE'):
            MigrationExecutor(connection).migrate([('agents', '0031_agentrolloutcampaign_agentrolloutwave_and_more')])
        MigrationExecutor(connection).migrate([('agents', '0033_agentrolloutcampaign_auto_pause_policy_and_more')])
        self.assertEqual(c.targets.get().state, 'queued')
