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
    'NIGHTOWL_PRINTER_CAMPAIGNS_VERIFICATION_CONCURRENCY': 5,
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


def _valid_pending_install_result(job, endpoint):
    params = job.payload['parameters']
    snapshot = json.loads(params['profile_snapshot_json'])
    queue_name = snapshot['configuration']['connection']['path']
    observation = {'observation': 'absent', 'context': 'service', 'session_effectiveness': 'unavailable',
        'queue': None, 'port': None}
    return {'machine_id': endpoint.machine_id, 'output': {
        'schema_version': 2, 'action_id': 'printer_profile_operation', 'action_version': 2,
        'success': True, 'machine_id': endpoint.machine_id, 'profile_id': snapshot['profile_id'],
        'revision': snapshot['revision'], 'configuration_sha256': snapshot['configuration_sha256'],
        'operation': params['operation'], 'state': 'pending_install', 'queue_name': queue_name,
        'changed': True, 'requires_logon': True, 'error_code': '',
        'evidence': {'before': observation, 'after': observation}}}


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
    def test_removed_endpoint_allowlist_does_not_block_explicit_campaign_cohort(self):
        result = preview_printer_campaign(self.operator, profile_id=self.profile.pk, revision=1,
            operation='install', endpoint_ids=[str(self.machine.pk)])
        self.assertEqual(result['summary'], {'ready': 1})
        self.assertEqual(result['targets'][0]['endpoint_uuid'], str(self.machine.pk))

    @override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=('00000000-0000-0000-0000-000000000000',))
    def test_explicit_campaign_cohort_uses_selected_endpoint_identity(self):
        result = preview_printer_campaign(self.operator, profile_id=self.profile.pk, revision=1,
            operation='install', endpoint_ids=[str(self.machine.pk)])
        self.assertEqual(result['targets'][0]['state'], PrinterOperationCampaignTarget.STATE_READY)
        self.assertEqual(result['targets'][0]['endpoint_uuid'], str(self.machine.pk))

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

    def test_dispatch_disabled_still_reconciles_existing_terminal_job(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get()
            job = target.current_job
            job.status = AgentJob.STATUS_COMPLETED
            job.result = _valid_pending_install_result(job, self.machine)
            job.save(update_fields=['status', 'result'])
            with override_settings(NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED=False,
                    NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED=False):
                result = process_printer_campaigns(dry_run=False)
        target.refresh_from_db()
        self.assertFalse(result['enabled'])
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_PENDING_INSTALL)
        self.assertIsNone(target.current_job_id)
        self.assertEqual(AgentJob.objects.count(), 1)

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

    def test_resume_rematerializes_pre_dispatch_cancel_without_retry_budget(self):
        from .printer_campaigns import printer_campaign_retry_dispatch_authorized
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get()
            first_job = target.current_job
            control_printer_campaign(self.operator, campaign.pk, 'pause', 'Pause before agent pull')
            control_printer_campaign(self.operator, campaign.pk, 'resume', 'Resume without execution retry')
            result = process_printer_campaigns(dry_run=False)
            from .printer_campaigns import validate_printer_campaign_job_for_dispatch
            target.refresh_from_db()
            validate_printer_campaign_job_for_dispatch(target.current_job)
        target.refresh_from_db()
        attempts = list(target.attempts.order_by('ordinal'))
        self.assertEqual(result['admitted'], 1)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0].reason_code, 'campaign_paused_before_dispatch')
        self.assertTrue(attempts[1].result_snapshot['rematerialization'])
        self.assertEqual(attempts[1].result_snapshot['previous_job_id'], str(first_job.pk))
        self.assertEqual(target.retry_count, 0)
        self.assertEqual(target.materialized_count, 2)
        self.assertEqual(target.dispatched_count, 0)
        self.assertTrue(printer_campaign_retry_dispatch_authorized(attempts[1]))

    def test_transient_policy_condition_cancel_rematerializes_without_execution_retry(self):
        from agents.printer_campaigns import _pre_dispatch_cancellation_is_transient
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get()
            first_attempt = target.attempts.get()
            first_job = target.current_job
            first_job.status = AgentJob.STATUS_CANCELLED
            first_job.error_code = 'PRINTER_POLICY_CONDITION_NOT_MET'
            first_job.finished_at = timezone.now()
            first_job.save(update_fields=['status', 'error_code', 'finished_at'])
            first_attempt.outcome = 'cancelled'
            first_attempt.reason_code = 'condition_not_met'
            first_attempt.reconciled_at = first_job.finished_at
            first_attempt.save(update_fields=['outcome', 'reason_code', 'reconciled_at'])
            target.current_job = None
            target.state = PrinterOperationCampaignTarget.STATE_WAITING_CONDITION
            target.reason_code = 'condition_not_met'
            target.save(update_fields=['current_job', 'state', 'reason_code', 'updated_at'])
            self.assertTrue(_pre_dispatch_cancellation_is_transient(first_attempt))
            result = process_printer_campaigns(dry_run=False)
            target.refresh_from_db()
            attempt = target.attempts.order_by('-ordinal').first()
            self.assertTrue(attempt.result_snapshot['rematerialization'])
            self.assertEqual(attempt.result_snapshot['previous_job_id'], str(first_job.pk))
            self.assertEqual(target.retry_count, 0)
            self.assertEqual(target.materialized_count, 2)
            self.assertEqual(result['admitted'], 1)

    def test_operator_cancellation_is_not_eligible_for_pre_dispatch_rematerialization(self):
        from agents.printer_campaigns import _pre_dispatch_cancellation_is_transient
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            attempt = campaign.targets.get().attempts.get()
            attempt.outcome = 'cancelled'
            attempt.reason_code = 'campaign_cancelled_before_dispatch'
            attempt.save(update_fields=['outcome', 'reason_code'])
        self.assertFalse(_pre_dispatch_cancellation_is_transient(attempt))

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

    def test_capability_revocation_blocks_unqueued_campaign_target(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            snapshot = self.machine.inventory_snapshots.filter(raw_payload__snapshot_source='heartbeat').latest('collected_at')
            snapshot.raw_payload['agent']['capabilities'] = ['jobs_protocol_v2']
            snapshot.save(update_fields=['raw_payload'])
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

    def test_terminal_verification_job_is_reconciled_even_after_campaign_completed(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            target = campaign.targets.get()
            target.state = PrinterOperationCampaignTarget.STATE_PENDING_INSTALL
            target.save(update_fields=['state', 'updated_at'])
            campaign.state = PrinterOperationCampaign.STATE_COMPLETED
            campaign.save(update_fields=['state'])
            verify = queue_campaign_verification(self.operator, campaign.pk, target.pk, str(uuid.uuid4()))
            AgentJob.objects.filter(pk=verify.pk).update(status=AgentJob.STATUS_FAILED,
                error_code='SYNTHETIC_VERIFICATION_FAILURE')
            process_printer_campaigns(dry_run=False)
        target.refresh_from_db()
        attempt = target.attempts.get(job=verify)
        self.assertIsNone(target.current_job_id)
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_PENDING_INSTALL)
        self.assertEqual(target.reason_code, 'SYNTHETIC_VERIFICATION_FAILURE')
        self.assertEqual(attempt.reason_code, 'SYNTHETIC_VERIFICATION_FAILURE')

    def test_completed_verification_replay_preserves_idempotency_snapshot(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            target = campaign.targets.get()
            target.state = PrinterOperationCampaignTarget.STATE_INCONCLUSIVE
            target.save(update_fields=['state', 'updated_at'])
            request_id = str(uuid.uuid4())
            verify = queue_campaign_verification(self.operator, campaign.pk, target.pk, request_id)
            verify.status = AgentJob.STATUS_COMPLETED
            verify.result = _valid_pending_install_result(verify, self.machine)
            verify.save(update_fields=['status', 'result'])
            process_printer_campaigns(dry_run=False)
            attempt = target.attempts.get(job=verify)
            self.assertTrue(attempt.result_snapshot['verification_only'])
            self.assertEqual(attempt.result_snapshot['campaign_operation'], campaign.operation)
            replay = queue_campaign_verification(self.operator, campaign.pk, target.pk, request_id)
        self.assertEqual(replay.pk, verify.pk)
        self.assertEqual(AgentJob.objects.filter(correlation_id=request_id).count(), 1)

    def test_expired_read_only_verification_does_not_consume_mutation_retry_budget(self):
        from agents.printer_campaigns import _reconcile_target
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            target = campaign.targets.get()
            target.state = PrinterOperationCampaignTarget.STATE_PENDING_INSTALL
            target.save(update_fields=['state', 'updated_at'])
            verify = queue_campaign_verification(self.operator, campaign.pk, target.pk, str(uuid.uuid4()))
            verify.expires_at = timezone.now() - timedelta(seconds=1)
            verify.save(update_fields=['expires_at'])
            attempt = target.attempts.get(job=verify)
            target.refresh_from_db()
            _reconcile_target(target, timezone.now())
        target.refresh_from_db()
        attempt.refresh_from_db()
        campaign.refresh_from_db()
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_PENDING_INSTALL)
        self.assertEqual(target.reason_code, 'verification_expired_before_dispatch')
        self.assertIsNone(target.current_job_id)
        self.assertEqual(target.retry_count, 0)
        self.assertEqual(campaign.max_additional_retries, 3)
        self.assertEqual(attempt.outcome, 'expired')
        self.assertFalse(attempt.result_snapshot.get('retry_scheduled', True))

    def test_conflicting_receipt_prevents_success_and_clean_late_ack_reconciles(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            process_printer_campaigns(dry_run=False)
            target = campaign.targets.get()
            job = target.current_job
            job.status = AgentJob.STATUS_COMPLETED
            job.result = _valid_pending_install_result(job, self.machine)
            job.save(update_fields=['status', 'result'])
            receipt = AgentJobResultReceipt.objects.create(result_id='printer-campaign-conflict-ack',
                job=job, endpoint=self.machine, payload_sha256='b' * 64,
                first_payload={'status': AgentJob.STATUS_FAILED}, conflict_count=1,
                last_conflict_at=timezone.now())
            target.last_result_snapshot = {'preserved': 'earlier-evidence'}
            target.save(update_fields=['last_result_snapshot'])
            process_printer_campaigns(dry_run=False)
        target.refresh_from_db()
        attempt = target.attempts.get(job=job)
        receipt.refresh_from_db()
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target.last_result_snapshot, {'preserved': 'earlier-evidence'})
        self.assertEqual(attempt.reason_code, 'conflicting_result_receipt')
        self.assertEqual(receipt.first_payload, {'status': AgentJob.STATUS_FAILED})

        clean_endpoint, _ = self.make_endpoint('CLEAN-LATE-ACK-PRINTER')
        clean_allowlist = (str(clean_endpoint.pk),)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=clean_allowlist):
            clean_campaign, _ = self.create_campaign([clean_endpoint.pk])
            process_printer_campaigns(dry_run=False)
            clean_target = clean_campaign.targets.get()
            late_job = clean_target.current_job
            late_job.status = AgentJob.STATUS_TIMED_OUT
            late_job.dispatched_at = timezone.now()
            late_job.finished_at = timezone.now()
            late_job.save(update_fields=['status', 'dispatched_at', 'finished_at'])
            process_printer_campaigns(dry_run=False)
            clean_target.refresh_from_db()
            self.assertEqual(clean_target.state, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE)
            self.assertIsNone(clean_target.current_job_id)
            late_job.refresh_from_db()
            late_job.status = AgentJob.STATUS_COMPLETED
            late_job.result = _valid_pending_install_result(late_job, clean_endpoint)
            late_job.save(update_fields=['status', 'result'])
            process_printer_campaigns(dry_run=False)
        clean_target.refresh_from_db()
        self.assertEqual(clean_target.state, PrinterOperationCampaignTarget.STATE_PENDING_INSTALL)
        self.assertIsNone(clean_target.current_job_id)

    def test_verification_request_replay_is_idempotent_before_active_job_conflict(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            campaign, _ = self.create_campaign()
            target = campaign.targets.get()
            target.state = PrinterOperationCampaignTarget.STATE_INCONCLUSIVE
            target.save(update_fields=['state', 'updated_at'])
            request_id = str(uuid.uuid4())
            first = queue_campaign_verification(self.operator, campaign.pk, target.pk, request_id)
            replay = queue_campaign_verification(self.operator, campaign.pk, target.pk, request_id)
            self.assertEqual(first.pk, replay.pk)
            with self.assertRaisesRegex(PrinterCampaignError, 'printer_campaign_request_id_conflict'):
                queue_campaign_verification(self.operator, campaign.pk, uuid.uuid4(), request_id)

    def test_campaign_frozen_admission_limit_is_honored_after_runtime_limit_changes(self):
        endpoints = [self.machine]
        for index in range(2):
            endpoint, _ = self.make_endpoint(f'FROZEN-ADMISSION-{index}')
            endpoints.append(endpoint)
        allow = tuple(str(endpoint.pk) for endpoint in endpoints)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=allow,
                NIGHTOWL_PRINTER_CAMPAIGNS_ADMISSION_PER_ROUND=2):
            campaign, _ = self.create_campaign([endpoint.pk for endpoint in endpoints], concurrency=5)
        self.assertEqual(campaign.admission_limit, 2)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=allow,
                NIGHTOWL_PRINTER_CAMPAIGNS_ADMISSION_PER_ROUND=25):
            result = process_printer_campaigns(dry_run=False)
        self.assertEqual(result['admitted'], 2)
        self.assertEqual(campaign.targets.filter(state=PrinterOperationCampaignTarget.STATE_QUEUED).count(), 2)

    def test_read_only_verification_has_separate_bounded_slots_and_endpoint_exclusion(self):
        second, _ = self.make_endpoint('VERIFY-SECOND-PRINTER')
        third, _ = self.make_endpoint('VERIFY-THIRD-PRINTER')
        allow = (str(self.machine.pk), str(second.pk), str(third.pk))
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=allow,
                NIGHTOWL_PRINTER_CAMPAIGNS_VERIFICATION_CONCURRENCY=1):
            campaign, _ = self.create_campaign([self.machine.pk, second.pk, third.pk], concurrency=1)
            first_target = campaign.targets.get(endpoint_uuid_snapshot=self.machine.pk)
            second_target = campaign.targets.get(endpoint_uuid_snapshot=second.pk)
            third_target = campaign.targets.get(endpoint_uuid_snapshot=third.pk)
            for target in (first_target, second_target):
                target.state = PrinterOperationCampaignTarget.STATE_INCONCLUSIVE
                target.save(update_fields=['state', 'updated_at'])
            verify = queue_campaign_verification(self.operator, campaign.pk, first_target.pk, str(uuid.uuid4()))
            with self.assertRaisesRegex(ValueError, 'printer_verification_concurrency_limit'):
                queue_campaign_verification(self.operator, campaign.pk, second_target.pk, str(uuid.uuid4()))
            with self.assertRaisesRegex(ValueError, 'printer_operation_reconciliation_required|job_conflict'):
                create_printer_operation_job(self.operator, self.machine.pk, self.profile.pk, 1,
                    'install', str(uuid.uuid4()), str(self.machine.pk))
            result = process_printer_campaigns(dry_run=False)
        first_target.refresh_from_db(); second_target.refresh_from_db()
        third_target.refresh_from_db()
        self.assertEqual(verify.payload['parameters']['operation'], 'verify')
        self.assertEqual(first_target.state, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE)
        self.assertEqual(second_target.state, PrinterOperationCampaignTarget.STATE_INCONCLUSIVE)
        self.assertEqual(third_target.state, PrinterOperationCampaignTarget.STATE_QUEUED)
        self.assertEqual(result['admitted'], 1)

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
    def test_concurrent_verification_replays_materialize_one_job(self):
        from concurrent.futures import ThreadPoolExecutor
        operator = get_user_model().objects.create_superuser('printer-campaign-verify-replay-pg')
        profile, revision = _approved_unc_profile(operator)
        endpoint, _token = AgentMachine.create_with_token(hostname='VERIFY-REPLAY-PRINTER-PG',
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
                endpoint_ids=[str(endpoint.pk)], confirmation=True, reason='PostgreSQL idempotency regression')
            target = campaign.targets.get()
            target.state = PrinterOperationCampaignTarget.STATE_INCONCLUSIVE
            target.save(update_fields=['state', 'updated_at'])
            request_id = str(uuid.uuid4())
            def request_verification():
                close_old_connections()
                try:
                    return str(queue_campaign_verification(operator, campaign.pk, target.pk, request_id).pk)
                finally:
                    close_old_connections()
            with ThreadPoolExecutor(max_workers=2) as pool:
                job_ids = list(pool.map(lambda _item: request_verification(), range(2)))
        self.assertEqual(job_ids[0], job_ids[1])
        self.assertEqual(AgentJob.objects.filter(endpoint=endpoint,
            correlation_id=request_id).count(), 1)
        self.assertEqual(PrinterOperationCampaignAttempt.objects.filter(target=target,
            request_id=request_id).count(), 1)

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
