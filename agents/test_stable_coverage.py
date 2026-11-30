from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from threading import Event
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings

from . import test_stable_rollout as fixtures
from .fleet_policy import PolicyContractError
from .models import (AgentJob, AgentJobResultReceipt, AgentMachine, AgentOperationalStatus,
                     AgentRelease, AgentReleaseGroup, AgentRolloutAttempt, AgentRolloutCampaign,
                     AgentRolloutCoverageRound, AuditEvent, InventorySnapshot)
from .rollout_campaigns import create_agent_rollout_campaign_from_preview, transition_campaign, transition_wave
from .rollout_dispatch import dispatch_rollout_campaign
from .rollout_reconcile import reconcile_rollout_campaign, summarize_rollout_campaign
from .rollout_retry import prepare_due_stable_retries
from .rollout_runner import run_rollout_round
from .services import build_agent_rollout_preview, publish_agent_release
from .stable_coverage import discover_stable_coverage
from .views import _update_agent_dispatch_block_reason


settings = override_settings(
    NIGHTOWL_STABLE_DESKTOP_ROLLOUT_ENABLED=True, NIGHTOWL_STABLE_DESKTOP_ROLLOUT_BATCH_SIZE=1,
    NIGHTOWL_ROLLOUT_ORCHESTRATOR_ENABLED=True, NIGHTOWL_AUTOMATIC_ROLLOUT_ENABLED=True,
)


class CoverageFixture:
    clone = fixtures.StableRolloutTests.clone
    scoped = False

    def setUp(self):
        fixtures.StableRolloutTests.setUp(self)
        AgentRelease.objects.filter(pk=self.release.pk).update(status='draft')
        publication = patch('agents.stable_rollout.start_on_publication') if self.scoped else nullcontext()
        with patch('django.utils.timezone.now', return_value=self.now), publication:
            self.release = publish_agent_release(self.release, self.actor, 'Synthetic Stable approval',
                                                 rollout_percentage=100, rollout_paused=False)
        if not self.scoped:
            self.original = AgentRolloutCampaign.objects.get(release=self.release)
            return
        self.scope = AgentReleaseGroup.objects.create(name='Authorized scope', slug='authorized-scope')
        self.machine.rollout_groups.add(self.scope)
        groups = [str(self.scope.pk)]
        preview = build_agent_rollout_preview(self.release, now=self.now, target_group_ids=groups)
        campaign = create_agent_rollout_campaign_from_preview(self.release, {
            'cohort_schema': 1, 'expected_cohort_hash': preview['cohort_hash'],
            'wave_plan': [{'remaining': True}], 'reason': 'Synthetic approval', 'target_group_ids': groups,
        }, self.actor, now=self.now)
        transition_campaign(campaign, 'running', self.actor, 'Synthetic start', now=self.now)
        wave = transition_wave(campaign.waves.get(), 'ready', self.actor, 'Synthetic prepare', now=self.now)
        transition_wave(wave, 'running', self.actor, 'Synthetic start', now=self.now)
        self.original = AgentRolloutCampaign.objects.get(release=self.release)

    def complete(self, campaign):
        wave = transition_wave(campaign.waves.get(), 'observing', self.actor, 'Synthetic observation', now=self.now)
        transition_wave(wave, 'completed', self.actor, 'Synthetic completion', now=self.now)
        transition_campaign(campaign, 'completed', self.actor, 'Synthetic completion', now=self.now)

    def discover(self):
        return discover_stable_coverage(now=self.now)

    def fail_download(self, job, *, at):
        result_id = f'synthetic-download-failure-{job.pk}-{at.timestamp()}'
        result = {'error_code': 'UPDATE_DOWNLOAD_FAILED'}
        AgentJob.objects.filter(pk=job.pk).update(
            status=AgentJob.STATUS_FAILED, error_code='UPDATE_DOWNLOAD_FAILED',
            result_id=result_id, result_received_at=at, finished_at=at, result=result)
        AgentJobResultReceipt.objects.create(
            result_id=result_id, job_id=job.pk, endpoint_id=job.endpoint_id,
            payload_sha256='a' * 64,
            first_payload={'job_id': str(job.pk), 'status': 'failed',
                           'error_code': 'UPDATE_DOWNLOAD_FAILED', 'result': result})
        return AgentJob.objects.get(pk=job.pk)

    def newer(self, *, status='published'):
        fields = ('package_url', 'checksum_url', 'manifest_url', 'signature_url', 'sha256', 'size',
                  'manifest_sha256', 'signature_sha256', 'signature_key_id', 'signature_valid', 'legacy_unsigned')
        return AgentRelease.objects.create(
            version='0.1.2', channel='stable', source_channel='stable', status=status,
            rollout_percentage=100, released_at=self.now, **{field: getattr(self.release, field) for field in fields})


@settings
class StableCoverageTests(CoverageFixture, TestCase):
    def test_zero_initial_eligible_publishes_approved_anchor_for_later_desktop(self):
        # A superseded campaign must first reach a governed terminal state;
        # its active endpoint reservation must not be bypassed by catch-up.
        self.complete(self.original)
        release = self.newer(status='draft')
        AgentMachine.objects.filter(pk=self.machine.pk).update(update_channel='development')
        release = publish_agent_release(release, self.actor, 'Synthetic Stable approval',
                                         rollout_percentage=100, rollout_paused=False)
        anchor = AgentRolloutCampaign.objects.get(release=release)
        self.assertEqual(anchor.state, 'completed')
        self.assertEqual(anchor.eligible_count, 0)
        self.assertEqual(anchor.approved_by_id, self.actor.pk)
        self.assertFalse(anchor.waves.exists())

        AgentMachine.objects.filter(pk=self.machine.pk).update(update_channel='stable')
        later = self.machine
        record = AgentRolloutCoverageRound.objects.get(pk=discover_stable_coverage(now=self.now))
        self.assertEqual(record.campaign_id, anchor.pk)
        self.assertEqual(list(record.execution_campaign.targets.values_list('endpoint_id', flat=True)), [later.pk])

    def test_proven_download_failure_waits_backoff_then_reuses_target_with_history(self):
        result = dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        first_job = target.agent_job
        self.fail_download(first_job, at=self.now)

        summary = reconcile_rollout_campaign(self.original, now=self.now)
        target.refresh_from_db()
        first_attempt = target.attempts.get()
        self.assertEqual(target.state, 'running')
        self.assertEqual(first_attempt.outcome, 'retry_scheduled')
        self.assertEqual(summary['metrics']['attempts_retry_scheduled'], 1)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(minutes=14)), 0)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(minutes=15)), 1)
        ready_summary = reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=15))
        target.refresh_from_db()
        self.assertEqual(target.agent_job_id, first_job.pk)
        self.assertEqual(target.state, 'running')
        self.assertEqual(ready_summary['metrics']['attempts_retry_ready'], 1)
        second = dispatch_rollout_campaign(self.original, now=self.now + timedelta(minutes=15))
        target.refresh_from_db()
        self.assertEqual(second['created_count'], 1)
        self.assertEqual(target.attempts.count(), 2)
        self.assertNotEqual(target.attempts.order_by('-ordinal').first().job_id, first_job.pk)
        self.assertTrue(AgentJob.objects.filter(pk=first_job.pk, status=AgentJob.STATUS_FAILED).exists())
        second_job = target.attempts.order_by('-ordinal').first().job
        self.fail_download(second_job, at=self.now + timedelta(minutes=15))
        reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=15))
        second_attempt = target.attempts.order_by('-ordinal').first()
        self.assertEqual(second_attempt.outcome, 'retry_scheduled')
        self.assertEqual(second_attempt.retry_after, self.now + timedelta(minutes=75))

    def test_timeout_is_inconclusive_and_never_rearmed_blindly(self):
        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        job = target.agent_job
        job.status = AgentJob.STATUS_TIMED_OUT
        job.error_code = 'JOB_TIMEOUT'
        job.result_received_at = None
        job.save(update_fields=['status', 'error_code', 'result_received_at'])

        summary = reconcile_rollout_campaign(self.original, now=self.now)
        target.refresh_from_db()
        attempt = target.attempts.get()
        self.assertEqual(target.state, 'running')
        self.assertEqual(attempt.outcome, 'inconclusive')
        self.assertEqual(summary['metrics']['attempts_inconclusive'], 1)
        audit_count = AuditEvent.objects.filter(event_type='rollout.attempt_reconciled').count()
        reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=1))
        self.assertEqual(AuditEvent.objects.filter(event_type='rollout.attempt_reconciled').count(), audit_count)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(days=1)), 0)
        self.assertEqual(dispatch_rollout_campaign(self.original, now=self.now + timedelta(days=1))['created_count'], 0)

    def test_four_attempt_cycle_uses_all_backoffs_then_auto_pauses_on_exhaustion(self):
        from .rollout_governance import evaluate_rollout_governance

        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        current_job = target.agent_job
        due_at = self.now
        for ordinal, delay in enumerate((timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4)), 1):
            failed_at = due_at
            self.fail_download(current_job, at=failed_at)
            reconcile_rollout_campaign(self.original, now=failed_at)
            attempt = target.attempts.get(ordinal=ordinal)
            self.assertEqual(attempt.outcome, 'retry_scheduled')
            due_at = failed_at + delay
            AgentMachine.objects.filter(pk=target.endpoint_id).update(status='online', last_seen_at=due_at)
            self.assertEqual(prepare_due_stable_retries(self.original.pk, now=due_at - timedelta(seconds=1)), 0)
            self.assertEqual(prepare_due_stable_retries(self.original.pk, now=due_at), 1)
            dispatched = dispatch_rollout_campaign(self.original, now=due_at)
            self.assertEqual(dispatched['created_count'], 1,
                             f'expected retry attempt {ordinal + 1}: {dispatched["plan"]}')
            current_job = target.attempts.get(ordinal=ordinal + 1).job

        failed_at = due_at
        self.fail_download(current_job, at=failed_at)
        summary = reconcile_rollout_campaign(self.original, now=failed_at)
        target.refresh_from_db()
        self.assertEqual(target.state, 'failed')
        self.assertEqual(target.attempts.get(ordinal=4).outcome, 'exhausted')
        self.assertEqual(target.attempts.count(), 4)
        self.assertEqual(summary['metrics']['attempts_exhausted'], 1)
        decision = evaluate_rollout_governance(self.original, now=failed_at)
        self.assertTrue(decision['auto_pause_required'])
        self.assertEqual(decision['reason_code'], 'auto_pause_failed')

    def test_pause_during_backoff_blocks_retry_until_authorized_resume(self):
        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        self.fail_download(target.agent_job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        transition_campaign(self.original, 'paused', self.actor, 'Synthetic pause during retry', now=self.now)
        due = self.now + timedelta(minutes=15)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=due), 0)
        transition_campaign(self.original, 'running', self.actor, 'Authorized retry resume', now=due)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=due), 1)
        self.assertEqual(dispatch_rollout_campaign(self.original, now=due)['created_count'], 1)

    def test_late_receipt_conflict_cancels_scheduled_retry_and_remains_hard_stop(self):
        from .rollout_governance import evaluate_rollout_governance

        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        job = self.fail_download(target.agent_job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        attempt = target.attempts.get()
        self.assertEqual(attempt.outcome, 'retry_scheduled')
        AgentJobResultReceipt.objects.filter(job=job, result_id=job.result_id).update(conflict_count=1)

        summary = reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=15))

        attempt.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(attempt.outcome, 'inconclusive')
        self.assertEqual(attempt.reason_code, 'result_receipt_conflict')
        self.assertEqual(target.state, 'running')
        self.assertEqual(summary['metrics']['receipt_conflict'], 1)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(hours=1)), 0)
        self.assertEqual(evaluate_rollout_governance(self.original, now=self.now)['reason_code'], 'auto_pause_receipt_conflict')

    def test_binding_corruption_after_backoff_schedule_is_hard_stop_not_retry(self):
        from .rollout_governance import evaluate_rollout_governance

        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        job = self.fail_download(target.agent_job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        payload = dict(job.payload)
        payload['rollout_metadata'] = dict(payload['rollout_metadata'], target_id='wrong-target')
        AgentJob.objects.filter(pk=job.pk).update(payload=payload)

        summary = reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=15))

        attempt = target.attempts.get()
        self.assertEqual(attempt.outcome, 'permanent_failure')
        self.assertEqual(attempt.reason_code, 'rollout_job_binding_invalid')
        self.assertEqual(summary['metrics']['binding_invalid'], 1)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(hours=1)), 0)
        self.assertEqual(evaluate_rollout_governance(self.original, now=self.now)['reason_code'], 'auto_pause_binding_invalid')

    def test_permanent_signature_failure_after_backoff_schedule_overrides_retry(self):
        from .rollout_governance import evaluate_rollout_governance

        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        job = self.fail_download(target.agent_job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        receipt = AgentJobResultReceipt.objects.get(job=job, result_id=job.result_id)
        payload = dict(receipt.first_payload)
        payload['error_code'] = 'SIGNATURE_INVALID'
        AgentJobResultReceipt.objects.filter(pk=receipt.pk).update(first_payload=payload)
        result = dict(job.result, error_code='SIGNATURE_INVALID')
        AgentJob.objects.filter(pk=job.pk).update(error_code='SIGNATURE_INVALID', result=result)

        summary = reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=15))

        attempt = target.attempts.get()
        target.refresh_from_db()
        self.assertEqual((attempt.outcome, attempt.reason_code), ('permanent_failure', 'signature_invalid'))
        self.assertIsNone(attempt.retry_after)
        self.assertEqual(target.state, 'failed')
        self.assertEqual(summary['metrics']['attempts_permanent_failure'], 1)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(hours=1)), 0)
        self.assertEqual(evaluate_rollout_governance(self.original, now=self.now)['reason_code'], 'auto_pause_failed')

    def test_download_error_without_exact_receipt_never_authorizes_retry(self):
        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        job = target.agent_job
        AgentJob.objects.filter(pk=job.pk).update(
            status=AgentJob.STATUS_FAILED, error_code='UPDATE_DOWNLOAD_FAILED',
            result_received_at=self.now, result_id='missing-bound-receipt')

        summary = reconcile_rollout_campaign(self.original, now=self.now)

        attempt = target.attempts.get()
        self.assertEqual((attempt.outcome, attempt.reason_code), ('inconclusive', 'retry_evidence_invalid'))
        self.assertIsNone(attempt.retry_after)
        self.assertEqual(summary['metrics']['attempts_inconclusive'], 1)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(days=1)), 0)

    def test_external_healthy_version_reconciles_as_already_current_not_install_success(self):
        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        failed_job = self.fail_download(target.agent_job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        AgentMachine.objects.filter(pk=target.endpoint_id).update(
            agent_version=self.release.version, last_seen_at=self.now + timedelta(minutes=1))
        AgentOperationalStatus.objects.create(
            endpoint_id=target.endpoint_id, installed_version=self.release.version,
            last_heartbeat_at=self.now + timedelta(minutes=1), health_indicator='healthy')

        summary = reconcile_rollout_campaign(self.original, now=self.now + timedelta(minutes=1))

        target.refresh_from_db()
        attempt = target.attempts.get()
        failed_job.refresh_from_db()
        self.assertEqual((target.state, target.agent_job_id), ('already_current', failed_job.pk))
        self.assertEqual(attempt.outcome, 'already_current')
        self.assertFalse(attempt.evidence['installation_attributed_to_campaign'])
        self.assertEqual(failed_job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(summary['metrics']['already_current'], 1)
        self.assertEqual(summary['metrics']['succeeded'], 0)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(hours=5)), 0)

    def test_insufficient_space_waits_for_fresh_system_volume_inventory(self):
        from .rollout_planning import build_rollout_dispatch_plan

        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        result_id = f'synthetic-space-{target.agent_job_id}'
        result = {'error_code': 'INSUFFICIENT_DISK_SPACE'}
        AgentJob.objects.filter(pk=target.agent_job_id).update(
            status='failed', error_code='INSUFFICIENT_DISK_SPACE', result_id=result_id,
            result_received_at=self.now, finished_at=self.now, result=result)
        AgentJobResultReceipt.objects.create(result_id=result_id, job_id=target.agent_job_id,
            endpoint_id=target.endpoint_id, payload_sha256='b' * 64,
            first_payload={'job_id': str(target.agent_job_id), 'status': 'failed',
                           'error_code': 'INSUFFICIENT_DISK_SPACE', 'result': result})
        reconcile_rollout_campaign(self.original, now=self.now)
        attempt = target.attempts.get()
        self.assertEqual(attempt.outcome, 'awaiting_condition')
        needed = self.release.size * 2
        InventorySnapshot.objects.create(machine=target.endpoint, collected_at=self.now, received_at=self.now,
            hostname=target.endpoint.hostname, disks=[
                {'letter': 'D:', 'free_bytes': needed * 3, 'is_system_drive': False},
                {'letter': 'C:', 'free_bytes': needed - 1, 'is_system_drive': True},
            ])
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=self.now + timedelta(minutes=5)), 0)
        InventorySnapshot.objects.create(machine=target.endpoint, collected_at=self.now + timedelta(minutes=6),
            received_at=self.now + timedelta(minutes=6), hostname=target.endpoint.hostname,
            disks=[{'letter': 'C:', 'free_bytes': needed, 'is_system_drive': True}])
        ready_at = self.now + timedelta(minutes=6)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=ready_at), 1)
        plan = build_rollout_dispatch_plan(self.original, now=ready_at)
        self.assertEqual(plan['selected_for_dispatch'], [str(target.pk)])
        self.assertEqual(dispatch_rollout_campaign(self.original, now=ready_at)['created_count'], 1)

    def test_superseded_original_stable_campaign_cannot_rearm_retry(self):
        from .rollout_planning import build_rollout_dispatch_plan

        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        self.fail_download(target.agent_job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        self.newer(status='published')
        due = self.now + timedelta(minutes=15)
        self.assertEqual(prepare_due_stable_retries(self.original.pk, now=due), 0)
        self.assertEqual(build_rollout_dispatch_plan(self.original, now=due)['targets'][0]['reason_code'], 'stable_release_superseded')

    def test_completed_original_new_endpoint_and_successive_rounds(self):
        self.complete(self.original)
        frozen = AgentRolloutCampaign.objects.values().get(pk=self.original.pk)
        first = self.clone()
        current = self.clone(agent_version=self.release.version)
        AgentOperationalStatus.objects.create(endpoint=current, health_indicator=AgentOperationalStatus.HEALTH_HEALTHY)
        protected = self.clone(model='Virtual Machine')
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.assertEqual(record.campaign_id, self.original.pk)
        self.assertEqual(record.execution_campaign.release_id, self.release.pk)
        self.assertEqual(record.execution_campaign.release_snapshot['stable_coverage_origin_id'], str(self.original.pk))
        self.assertEqual(record.execution_campaign.state, 'running')
        self.assertEqual(list(record.execution_campaign.targets.values_list('endpoint_id', flat=True)), [first.pk])
        outcomes = {entry['endpoint_id']: entry['reason'] for entry in record.target_snapshot}
        self.assertEqual(outcomes[str(current.pk)], 'already_current')
        self.assertEqual(outcomes[str(protected.pk)], 'stable_protected_device')
        self.assertEqual(record.already_current_count, 1)
        self.assertEqual(dispatch_rollout_campaign(record.execution_campaign, now=self.now)['created_count'], 1)
        self.complete(record.execution_campaign)
        self.assertIsNone(self.discover())
        second = self.clone()
        next_record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.assertEqual(next_record.sequence, 2)
        self.assertEqual(list(next_record.execution_campaign.targets.values_list('endpoint_id', flat=True)), [second.pk])
        self.assertEqual(AgentRolloutCampaign.objects.values().get(pk=self.original.pk), frozen)
        self.assertEqual(AgentJob.objects.count(), 1)

    def test_offline_and_late_policy_are_reconsidered(self):
        self.complete(self.original)
        offline = self.clone(status='offline')
        late = self.clone(update_policy='manual')
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.assertIsNone(record.execution_campaign_id)
        self.assertEqual(record.excluded_count, 2)
        self.assertIn('endpoint_offline', record.reason_summary)
        self.assertIsNone(self.discover())
        type(offline).objects.filter(pk=offline.pk).update(status='online', last_seen_at=self.now)
        type(late).objects.filter(pk=late.pk).update(update_policy='automatic')
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.assertCountEqual(record.execution_campaign.targets.values_list('endpoint_id', flat=True), [offline.pk, late.pk])
        self.assertIsNone(self.discover())

    def test_paused_and_aborted_campaigns_block_catch_up(self):
        self.clone()
        transition_campaign(self.original, 'paused', self.actor, 'Synthetic pause', now=self.now)
        self.assertIsNone(self.discover())
        transition_campaign(self.original, 'aborted', self.actor, 'Synthetic abort', now=self.now)
        self.assertIsNone(self.discover())
        self.assertEqual(AgentRolloutCampaign.objects.count(), 1)

    def test_original_approver_must_still_be_authorized(self):
        self.complete(self.original)
        self.clone()
        type(self.actor).objects.filter(pk=self.actor.pk).update(is_active=False)
        with self.assertRaisesMessage(PolicyContractError, 'forbidden'):
            self.discover()
        self.assertFalse(self.original.coverage_rounds.exists())

    def test_newer_release_blocks_old_discovery_and_dispatch(self):
        self.complete(self.original)
        self.clone()
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.newer(status='paused')
        with self.assertRaisesMessage(PolicyContractError, 'stable_release_superseded'):
            dispatch_rollout_campaign(record.execution_campaign, now=self.now)
        self.complete(record.execution_campaign)
        self.clone()
        self.assertIsNone(self.discover())
        self.assertFalse(AgentJob.objects.exists())

    def test_explicit_supersession_blocks_new_rounds(self):
        self.complete(self.original)
        self.clone()
        replacement = self.newer()
        AgentRelease.objects.filter(pk=self.release.pk).update(
            status=AgentRelease.STATUS_SUPERSEDED, replacement_release=replacement,
        )
        self.assertIsNone(self.discover())
        self.assertFalse(self.original.coverage_rounds.exists())

    def test_newer_release_blocks_delivery_of_queued_complementary_job(self):
        self.complete(self.original)
        endpoint = self.clone()
        campaign = AgentRolloutCoverageRound.objects.get(pk=self.discover()).execution_campaign
        dispatch_rollout_campaign(campaign, now=self.now)
        target = campaign.targets.get()
        wave = campaign.waves.get()
        self.newer()
        self.assertEqual(_update_agent_dispatch_block_reason(
            target.agent_job, endpoint, self.release, {campaign.pk: campaign},
            {wave.pk: wave}, {target.pk: target}, self.now,
        ), 'stable_catch_up_release_no_longer_applicable')

    def test_active_job_defers_selection_and_abort_of_executor_stops_future_rounds(self):
        self.complete(self.original)
        endpoint = self.clone()
        job = AgentJob.objects.create(endpoint=endpoint, job_type='update_agent', status='queued')
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.assertEqual(record.reason_summary, {'update_job_active': 1})
        self.assertIsNone(record.execution_campaign_id)
        AgentJob.objects.filter(pk=job.pk).update(status='completed')
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        transition_campaign(record.execution_campaign, 'aborted', self.actor, 'Synthetic abort', now=self.now)
        self.clone()
        self.assertIsNone(self.discover())
        self.assertEqual(AgentRolloutCampaign.objects.count(), 2)

    def test_invalid_binding_rejected(self):
        self.complete(self.original)
        self.clone()
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        record.execution_campaign = self.original
        with self.assertRaises(ValidationError):
            record.clean()
        record.execution_campaign = AgentRolloutCampaign(release=self.newer())
        with self.assertRaises(ValidationError):
            record.clean()

    def test_failed_round_rolls_back_campaign_and_audit(self):
        self.complete(self.original)
        self.clone()
        before = AuditEvent.objects.count()
        with patch.object(AgentRolloutCoverageRound, 'save', side_effect=RuntimeError('synthetic failure')):
            with self.assertRaisesMessage(RuntimeError, 'synthetic failure'):
                self.discover()
        self.assertFalse(self.original.coverage_rounds.exists())
        self.assertEqual(AgentRolloutCampaign.objects.count(), 1)
        self.assertEqual(AuditEvent.objects.count(), before)
        self.assertTrue(self.discover())


@settings
class StableCoverageScopedTests(CoverageFixture, TestCase):
    scoped = True

    def test_catch_up_inherits_original_group_scope(self):
        self.complete(self.original)
        within = self.clone()
        within.rollout_groups.add(self.scope)
        self.clone()
        record = AgentRolloutCoverageRound.objects.get(pk=self.discover())
        self.assertEqual(record.execution_campaign.target_group_ids_snapshot, [str(self.scope.pk)])
        self.assertEqual(list(record.execution_campaign.targets.values_list('endpoint_id', flat=True)), [within.pk])


@settings
@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL advisory and row locks')
class StableCoverageConcurrencyTests(CoverageFixture, TransactionTestCase):
    def test_concurrent_retry_scheduler_rearms_target_only_once(self):
        dispatch_rollout_campaign(self.original, now=self.now)
        target = self.original.targets.get()
        job = target.agent_job
        self.fail_download(job, at=self.now)
        reconcile_rollout_campaign(self.original, now=self.now)
        due = self.now + timedelta(minutes=15)

        def prepare():
            try:
                return prepare_due_stable_retries(self.original.pk, now=due)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.submit(prepare), pool.submit(prepare)
            results = sorted((first.result(timeout=30), second.result(timeout=30)))
        self.assertEqual(results, [0, 1])
        self.assertEqual(AgentRolloutAttempt.objects.filter(target=target, outcome='retry_ready').count(), 1)

    def test_discovery_transactions_serialize_even_without_runner_lock(self):
        self.complete(self.original)
        self.clone()
        entered, proceed, second_entered = Event(), Event(), Event()
        save = AgentRolloutCoverageRound.save

        def hold(instance, *args, **kwargs):
            entered.set()
            if not proceed.wait(15):
                raise RuntimeError('synthetic transaction timed out')
            return save(instance, *args, **kwargs)

        def discover(started=None):
            try:
                if started:
                    started.set()
                return self.discover()
            finally:
                connections.close_all()

        with patch.object(AgentRolloutCoverageRound, 'save', hold):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(discover)
                try:
                    self.assertTrue(entered.wait(15))
                    second = pool.submit(discover, second_entered)
                    self.assertTrue(second_entered.wait(15))
                finally:
                    proceed.set()
                self.assertIsNotNone(first.result(timeout=30))
                self.assertIsNone(second.result(timeout=30))
        self.assertEqual(self.original.coverage_rounds.count(), 1)
        self.assertEqual(AgentRolloutCampaign.objects.count(), 2)
        self.assertFalse(AgentJob.objects.exists())

    def test_two_runners_create_one_round_one_executor_one_job(self):
        self.complete(self.original)
        endpoint = self.clone()
        entered, proceed = Event(), Event()

        def discover(*, now):
            entered.set()
            if not proceed.wait(15):
                raise RuntimeError('synthetic runner timed out')
            return discover_stable_coverage(now=now)

        def run():
            try:
                return run_rollout_round(now=self.now)
            finally:
                connections.close_all()

        with patch('agents.rollout_runner.discover_stable_coverage', side_effect=discover):
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(run)
                try:
                    self.assertTrue(entered.wait(15))
                    self.assertEqual(run_rollout_round(now=self.now)['status'], 'already_running')
                finally:
                    proceed.set()
                self.assertEqual(first.result(timeout=30)['campaigns'][0]['created_count'], 1)
        self.assertEqual(run_rollout_round(now=self.now)['campaigns'][0]['created_count'], 0)
        self.assertEqual(self.original.coverage_rounds.count(), 1)
        self.assertEqual(AgentRolloutCampaign.objects.count(), 2)
        self.assertEqual(AgentJob.objects.filter(endpoint=endpoint).count(), 1)
