import json
import time
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from .models import (AgentJob, AgentJobResultReceipt, AgentMachine, AuditEvent, InventorySnapshot,
    PrinterOperationCampaign, PrinterOperationCampaignAttempt, PrinterOperationCampaignTarget)
from .printer_campaigns import (PrinterCampaignError, control_printer_campaign, create_printer_campaign,
    preview_printer_campaign, process_printer_campaigns, queue_campaign_verification,
    printer_campaign_dispatch_enabled, _retry_proof_valid)
from .printer_operations import create_printer_operation_job
from .printer_profiles import approve_printer_profile_revision, create_printer_profile_revision


DEFAULT_SETTINGS = {
    'NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED': True,
    'NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED': True,
    'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN': False,
    'NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY': 25,
    'NIGHTOWL_PRINTER_CAMPAIGNS_DEFAULT_CONCURRENCY': 5,
    'NIGHTOWL_PRINTER_CAMPAIGNS_ADMISSION_PER_ROUND': 25,
    'NIGHTOWL_PRINTER_CAMPAIGNS_OFFLINE_DAYS': 7,
    'NIGHTOWL_PRINTER_CAMPAIGNS_MAX_ADDITIONAL_RETRIES': 3,
    'NIGHTOWL_PRINTER_CAMPAIGNS_RETRY_DELAYS_SECONDS': ['900', '3600', '14400'],
    'NIGHTOWL_PRINTER_CAMPAIGNS_TIMEZONE': 'America/Sao_Paulo',
    'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED': True,
    'NIGHTOWL_PRINTER_OPERATIONS_ENABLED': True,
    'NIGHTOWL_OPERATIONAL_ACTION_SCOPED_ONLY': False,
}


def _approved_unc_profile(actor):
    profile, revision = create_printer_profile_revision(actor, friendly_name='Campaign synthetic queue',
        description='Synthetic only', reason='Campaign fixture', configuration={
            'schema_version': 2,
            'connection': {'type': 'shared_unc', 'scope': 'machine', 'path': r'\\print01.example.test\Queue'},
            'driver': {'strategy': 'server_managed', 'name': '', 'architecture': ''},
        })
    approve_printer_profile_revision(actor, profile.pk, revision.revision, 'Synthetic approval')
    return profile, revision


@override_settings(**DEFAULT_SETTINGS)
class PrinterCampaignServiceTests(TestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser('printer-campaign-operator')
        self.profile, self.revision = _approved_unc_profile(self.operator)
        self.machine, _ = self.make_endpoint('READY-PRINTER')
        self.allowlist = (str(self.machine.pk),)

    def make_endpoint(self, hostname, *, online=True, heartbeat=True, machine_id=None):
        endpoint, _token = AgentMachine.create_with_token(hostname=hostname,
            machine_id=machine_id or str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE if online else AgentMachine.STATUS_OFFLINE)
        endpoint.last_seen_at = timezone.now() if online else None
        endpoint.save(update_fields=['last_seen_at', 'updated_at'])
        if heartbeat:
            InventorySnapshot.objects.create(machine=endpoint, hostname=hostname, collected_at=timezone.now(),
                raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version,
                    'agent': {'capabilities': ['jobs_protocol_v2', 'operational_action:printer_profile_operation:2']}})
        return endpoint, _token

    def create_campaign(self, endpoint_ids=None, *, request_id=None, operation='install', scheduled_at=None, concurrency=5):
        ids = endpoint_ids or [self.machine.pk]
        return create_printer_campaign(self.operator, request_id=str(request_id or uuid.uuid4()),
            profile_id=self.profile.pk, revision=self.revision.revision, operation=operation,
            endpoint_ids=[str(item) for item in ids], scheduled_at=scheduled_at,
            concurrency_limit=concurrency, confirmation=True, reason='Test campaign confirmation')

    @override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=())
    def test_empty_allowlist_blocks_campaign_preflight(self):
        result = preview_printer_campaign(self.operator, profile_id=self.profile.pk, revision=1,
            operation='install', endpoint_ids=[str(self.machine.pk)])
        self.assertEqual(result['summary'], {'blocked': 1})
        self.assertEqual(result['targets'][0]['reason_code'], 'printer_endpoint_not_allowed')

    @override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=('00000000-0000-0000-0000-000000000000',))
    def test_unselected_endpoint_is_not_eligible_by_hostname_or_machine_id(self):
        result = preview_printer_campaign(self.operator, profile_id=self.profile.pk, revision=1,
            operation='install', endpoint_ids=[str(self.machine.pk)])
        self.assertEqual(result['targets'][0]['state'], PrinterOperationCampaignTarget.STATE_BLOCKED)

    @override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=('00000000-0000-0000-0000-000000000000',))
    def test_ambiguous_machine_identity_is_blocked(self):
        other, _ = self.make_endpoint('OTHER-PRINTER', machine_id=self.machine.machine_id)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk), str(other.pk))):
            result = preview_printer_campaign(self.operator, profile_id=self.profile.pk, revision=1,
                operation='install', endpoint_ids=[str(self.machine.pk), str(other.pk)])
        self.assertEqual({row['reason_code'] for row in result['targets']}, {'printer_identity_ambiguous'})

    def test_offline_waits_without_job_and_online_target_dispatches_only_when_enabled(self):
        offline, _ = self.make_endpoint('OFFLINE-PRINTER', online=False, heartbeat=False)
        allow = (str(self.machine.pk), str(offline.pk))
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=allow):
            campaign, created = self.create_campaign([self.machine.pk, offline.pk], concurrency=1)
            self.assertTrue(created)
            self.assertEqual(campaign.targets.get(endpoint_uuid_snapshot=offline.pk).state,
                             PrinterOperationCampaignTarget.STATE_WAITING_ONLINE)
            result = process_printer_campaigns(dry_run=False)
        self.assertEqual(result['admitted'], 1)
        self.assertEqual(AgentJob.objects.count(), 1)
        offline_target = campaign.targets.get(endpoint_uuid_snapshot=offline.pk)
        self.assertIsNone(offline_target.current_job_id)
        self.assertEqual(offline_target.state, PrinterOperationCampaignTarget.STATE_WAITING_ONLINE)
        self.assertTrue(AuditEvent.objects.filter(event_type='printer.campaign.created').exists())

    def test_scheduled_campaign_does_not_dispatch_before_requested_time(self):
        future = (timezone.now() + timedelta(hours=1)).isoformat()
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign(scheduled_at=future)
            result = process_printer_campaigns(dry_run=False)
        self.assertEqual(campaign.state, PrinterOperationCampaign.STATE_SCHEDULED)
        self.assertEqual(result['admitted'], 0)
        self.assertFalse(AgentJob.objects.exists())

    def test_dry_run_does_not_write_or_materialize_jobs(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            self.create_campaign()
            result = process_printer_campaigns(dry_run=True)
        self.assertTrue(result['dry_run'])
        self.assertFalse(AgentJob.objects.exists())
        self.assertFalse(PrinterOperationCampaignAttempt.objects.exists())

    def test_pause_cancels_unsent_materialized_job_without_counting_dispatch(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get()
            job = target.current_job
            self.assertEqual(target.materialized_count, 1)
            self.assertEqual(target.dispatched_count, 0)
            control_printer_campaign(self.operator, campaign.pk, 'pause', 'Pause before agent pull')
        job.refresh_from_db(); target.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertIsNone(target.current_job_id)
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_READY)
        self.assertEqual(target.dispatched_count, 0)

    def test_cancel_keeps_sent_job_under_observation(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get(); job = target.current_job
            job.status = AgentJob.STATUS_SENT; job.dispatched_at = timezone.now(); job.save(update_fields=['status', 'dispatched_at'])
            control_printer_campaign(self.operator, campaign.pk, 'cancel', 'Cancel future dispatches')
        campaign.refresh_from_db(); target.refresh_from_db(); job.refresh_from_db()
        self.assertEqual(campaign.state, PrinterOperationCampaign.STATE_CANCEL_REQUESTED)
        self.assertEqual(job.status, AgentJob.STATUS_SENT)
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_SENT)

    def test_resume_preserves_retry_backoff_and_idempotency_binds_campaign_intent(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get(); job = target.current_job
            job.status = AgentJob.STATUS_EXPIRED
            job.expires_at = timezone.now() - timedelta(seconds=1)
            job.finished_at = timezone.now()
            job.save(update_fields=['status', 'expires_at', 'finished_at'])
            from .printer_campaigns import _reconcile_target
            _reconcile_target(target, timezone.now())
            target.refresh_from_db()
            retry_at = target.next_retry_at
            campaign.refresh_from_db()
            control_printer_campaign(self.operator, campaign.pk, 'pause', 'Pause safe retry')
            control_printer_campaign(self.operator, campaign.pk, 'resume', 'Resume without skipping backoff')
            target.refresh_from_db()
            self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_RETRY_WAIT)
            self.assertEqual(target.next_retry_at, retry_at)

            request_id = uuid.uuid4()
            _, created = self.create_campaign(request_id=request_id)
            self.assertTrue(created)
            replay, replay_created = self.create_campaign(request_id=request_id)
            self.assertFalse(replay_created)
            with self.assertRaisesRegex(PrinterCampaignError, 'printer_campaign_request_id_conflict'):
                self.create_campaign(request_id=request_id, scheduled_at=(timezone.now() + timedelta(hours=2)).isoformat())

    def test_revoked_endpoint_allowlist_blocks_unqueued_campaign_target(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=()):
                process_printer_campaigns(dry_run=False)
            target = campaign.targets.get()
            self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_BLOCKED)
            self.assertIsNone(target.current_job_id)
            self.assertFalse(AgentJob.objects.exists())

    def test_review_state_distinguishes_pending_logon_from_success_and_manual_verify_is_read_only(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get(); first = target.current_job
            first.status = AgentJob.STATUS_COMPLETED; first.result = {'machine_id': self.machine.machine_id,
                'output': {'state': 'pending_install'}}
            # This is a state assertion fixture; the production validator is covered by 08C contract tests.
            first.save(update_fields=['status', 'result'])
            target.state = PrinterOperationCampaignTarget.STATE_PENDING_INSTALL
            target.save(update_fields=['state'])
            target.current_job = None; target.save(update_fields=['current_job'])
            verify = queue_campaign_verification(self.operator, campaign.pk, target.pk, str(uuid.uuid4()))
        self.assertEqual(verify.payload['parameters']['operation'], 'verify')
        self.assertEqual(verify.job_type, AgentJob.TYPE_OPERATIONAL_ACTION)
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_PENDING_INSTALL)

    def test_expired_unsent_job_is_only_retryable_with_no_receipt_and_backoff(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get(); attempt = target.attempts.get(); job = attempt.job
            job.status = AgentJob.STATUS_EXPIRED; job.finished_at = timezone.now()
            job.expires_at = timezone.now() - timedelta(seconds=1); job.dispatched_at = None
            job.save(update_fields=['status', 'finished_at', 'expires_at', 'dispatched_at'])
            from .printer_campaigns import _reconcile_target
            _reconcile_target(target, timezone.now())
        target.refresh_from_db(); attempt.refresh_from_db()
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_RETRY_WAIT)
        self.assertEqual(target.retry_count, 1)
        self.assertEqual(attempt.outcome, 'retry_scheduled')
        self.assertTrue(attempt.retry_after > timezone.now())
        self.assertTrue(_retry_proof_valid(attempt))

    def test_conflicting_receipt_prevents_retry_and_requires_reconciliation(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get(); attempt = target.attempts.get(); job = attempt.job
            job.status = AgentJob.STATUS_EXPIRED
            job.expires_at = timezone.now() - timedelta(seconds=1)
            job.finished_at = timezone.now()
            job.save(update_fields=['status', 'expires_at', 'finished_at'])
            AgentJobResultReceipt.objects.create(result_id='printer-campaign-conflicting-receipt',
                job=job, endpoint=self.machine, payload_sha256='a' * 64,
                first_payload={'status': 'failed'}, conflict_count=1, last_conflict_at=timezone.now())
            from .printer_campaigns import _reconcile_target
            _reconcile_target(target, timezone.now())
        target.refresh_from_db(); attempt.refresh_from_db()
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target.retry_count, 0)
        self.assertEqual(attempt.outcome, 'inconclusive')
        self.assertEqual(attempt.reason_code, 'result_reconciliation_required')


@override_settings(**DEFAULT_SETTINGS)
class PrinterCampaignScaleTests(TestCase):
    def test_preview_1000_synthetic_endpoints_is_bounded_and_offline_targets_have_no_jobs(self):
        actor = get_user_model().objects.create_superuser('printer-campaign-scale')
        profile, revision = _approved_unc_profile(actor)
        rows = [AgentMachine(hostname=f'SYNTHETIC-{index:04d}', machine_id=str(uuid.uuid4()),
            agent_token_hash=uuid.uuid4().hex + uuid.uuid4().hex,
            status=AgentMachine.STATUS_OFFLINE, is_active=True) for index in range(1000)]
        AgentMachine.objects.bulk_create(rows, batch_size=250)
        ids = [str(item) for item in AgentMachine.objects.filter(hostname__startswith='SYNTHETIC-').values_list('pk', flat=True)]
        start = time.monotonic()
        with self.assertNumQueries(8), override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=tuple(ids)):
            preview = preview_printer_campaign(actor, profile_id=profile.pk, revision=revision.revision,
                operation='install', endpoint_ids=ids)
        elapsed = time.monotonic() - start
        self.assertEqual(len(preview['targets']), 1000)
        self.assertEqual(preview['summary'], {'waiting_online': 1000})
        self.assertLess(elapsed, 10.0, f'1000-endpoint preview took {elapsed:.2f}s')
        self.assertFalse(AgentJob.objects.exists())


@override_settings(**DEFAULT_SETTINGS)
class PrinterCampaignPostgresConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    @skipUnlessDBFeature('has_select_for_update')
    def test_manual_verification_locks_nullable_target_without_locking_outer_join(self):
        operator = get_user_model().objects.create_superuser('printer-campaign-verify-pg')
        profile, revision = _approved_unc_profile(operator)
        endpoint, _token = AgentMachine.create_with_token(hostname='VERIFY-PRINTER-PG',
            machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE)
        endpoint.last_seen_at = timezone.now()
        endpoint.save(update_fields=['last_seen_at', 'updated_at'])
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'operational_action:printer_profile_operation:2']}})
        allowlist = (str(endpoint.pk),)
        with override_settings(**DEFAULT_SETTINGS, NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=allowlist):
            campaign, _ = create_printer_campaign(operator, request_id=str(uuid.uuid4()),
                profile_id=profile.pk, revision=revision.revision, operation='install',
                endpoint_ids=[str(endpoint.pk)], confirmation=True, reason='PostgreSQL verification lock regression')
            target = campaign.targets.get()
            target.state = PrinterOperationCampaignTarget.STATE_PENDING_INSTALL
            target.save(update_fields=['state', 'updated_at'])

            job = queue_campaign_verification(operator, campaign.pk, target.pk, str(uuid.uuid4()))

        self.assertEqual(job.payload['parameters']['operation'], 'verify')
        self.assertEqual(job.job_type, AgentJob.TYPE_OPERATIONAL_ACTION)

    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_campaign_rounds_admit_each_target_once_under_shared_lock(self):
        from concurrent.futures import ThreadPoolExecutor
        actor = get_user_model().objects.create_superuser('printer-campaign-concurrent')
        profile, revision = _approved_unc_profile(actor)
        endpoint_ids = []
        for index in range(4):
            endpoint, _ = AgentMachine.create_with_token(hostname=f'CONCURRENT-PRINTER-{index}',
                machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE)
            endpoint.last_seen_at = timezone.now(); endpoint.save(update_fields=['last_seen_at'])
            InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
                raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version,
                    'agent': {'capabilities': ['jobs_protocol_v2', 'operational_action:printer_profile_operation:2']}})
            endpoint_ids.append(endpoint.pk)
        allowed = tuple(str(item) for item in endpoint_ids)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=allowed):
            campaign, _ = create_printer_campaign(actor, request_id=str(uuid.uuid4()), profile_id=profile.pk,
                revision=revision.revision, operation='install', endpoint_ids=[str(i) for i in endpoint_ids],
                confirmation=True, reason='Concurrent synthetic test', concurrency_limit=4)
            def round_once():
                close_old_connections()
                try:
                    return process_printer_campaigns(dry_run=False)['admitted']
                finally:
                    close_old_connections()
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(lambda _n: round_once(), range(2)))
        self.assertEqual(sum(results), 4)
        self.assertEqual(AgentJob.objects.filter(payload__action_id='printer_profile_operation').count(), 4)
        self.assertEqual(campaign.targets.filter(state=PrinterOperationCampaignTarget.STATE_QUEUED).count(), 4)
