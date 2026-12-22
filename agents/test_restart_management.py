import uuid
from datetime import datetime, time, timedelta, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .models import (AgentJob, AgentJobResultReceipt, AgentMachine, AuditEvent,
                     EndpointRestartAttempt, EndpointRestartIntent, InventorySnapshot,
                     SoftwarePackageRecord)
from .native_actions import CURRENT_ACTIONS, OPERATIONAL_ACTIONS, NativeActionCatalogView
from .software_campaign_models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
from .restart_management import (approve_restart_intent, cancel_restart_intent,
                                 create_restart_intent, reconcile_restart_boot,
                                 reconcile_restart_job, reconcile_restart_job_failure,
                                 process_pending_restart_intents, _notice_fits_window,
                                 _assert_no_mutating_conflicts, _validate_agent_output, endpoint_allowed)


class RestartManagementTests(TestCase):
    def setUp(self):
        self.base_settings = override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
            NIGHTOWL_WINDOWS_RESTART_ENABLED=True, NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[],
            NIGHTOWL_WINDOWS_RESTART_CONCURRENCY=5, NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
        self.base_settings.enable()
        self.addCleanup(self.base_settings.disable)
        self.endpoint, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-RESTART', machine_id=str(uuid.uuid4()),
            os_name='Microsoft Windows 11 Pro', manufacturer='Synthetic', model='Desktop',
            last_seen_at=timezone.now())
        self.endpoint.os_name = 'Windows 11 Pro'
        self.endpoint.save(update_fields=['os_name'])
        self.user = get_user_model().objects.create_superuser('synthetic-restart', password='synthetic-only')
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=timezone.now(),
            received_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': self.endpoint.machine_id, 'agent_version': 'synthetic-1',
                'collections': {'system': {'machine_type': 'workstation'}},
                'agent': {'capabilities': ['jobs_protocol_v2', 'windows_restart:1']}})
        self.endpoint.agent_version = 'synthetic-1'
        self.endpoint.save(update_fields=['agent_version'])

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_endpoint_allowed_recognizes_vendor_prefixed_windows_os_name(self, _capability):
        self.endpoint.os_name = 'Microsoft Windows 11 Pro'
        self.endpoint.save(update_fields=['os_name'])
        allowed, reason = endpoint_allowed(self.endpoint)
        self.assertTrue(allowed, reason)

    def parameters(self, **changes):
        return {'mode': 'inform', 'reason': 'Synthetic restart evidence check',
            'maintenance_authorized': False, 'notice_minutes': 15, 'defer_minutes': 30,
            'max_deferrals': 3, 'window_start': '19:00', 'window_end': '23:00',
            'timezone': 'America/Sao_Paulo', 'confirm_restart': False, **changes}

    def create(self, mode='inform', *, request_id=None, **changes):
        return create_restart_intent(self.user, self.endpoint.pk,
            self.parameters(mode=mode, confirm_restart=mode != 'inform', **changes),
            request_id or str(uuid.uuid4()))

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_manual_restart_ignores_legacy_feature_and_endpoint_allowlist_gates(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ENABLED=False):
            intent, _ = self.create()
            self.assertEqual(intent.status, EndpointRestartIntent.STATUS_QUEUED)
            from .restart_management import endpoint_allowed
            self.assertEqual(endpoint_allowed(self.endpoint, manual=False), (False, 'restart_disabled'))

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_request_is_idempotent_and_binds_full_parameters(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            request_id = str(uuid.uuid4())
            intent, job = self.create(request_id=request_id)
            duplicate, same_job = self.create(request_id=request_id)
        self.assertEqual(intent.pk, duplicate.pk)
        self.assertEqual(job.pk, same_job.pk)
        self.assertEqual(EndpointRestartIntent.objects.count(), 1)
        self.assertEqual(AgentJob.objects.filter(job_type=AgentJob.TYPE_OPERATIONAL_ACTION).count(), 1)
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            with self.assertRaisesRegex(ValueError, 'request_id_conflict'):
                self.create(request_id=request_id, notice_minutes=20)

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_maintenance_authorization_requires_separate_permission(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            operator = get_user_model().objects.create_user('restart-requester', password='synthetic-only', is_staff=True)
            for permission in ('use_homologated_operations',):
                operator.user_permissions.add(__import__('django.contrib.auth.models', fromlist=['Permission']).Permission.objects.get(
                    content_type__app_label='agents', codename=permission))
            parameters = self.parameters(mode='authorized_window', maintenance_authorized=True,
                                         confirm_restart=True)
            with self.assertRaisesRegex(PermissionError, 'maintenance_authorization'):
                create_restart_intent(operator, self.endpoint.pk, parameters, str(uuid.uuid4()))

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_inform_result_is_terminal_and_never_requests_reboot(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            intent, job = self.create()
        job.status = AgentJob.STATUS_COMPLETED
        job.save(update_fields=['status'])
        output = {'schema_version': 1, 'action_id': 'windows_restart', 'action_version': 1,
            'intent_id': str(intent.pk), 'machine_id': self.endpoint.machine_id, 'phase': 'inspect',
            'state': 'observed', 'evidence': {'machine_id': self.endpoint.machine_id,
                'reboot_state': 'not_pending', 'session_state': 'indeterminate', 'sources': [],
                'sessions': [], 'collected_at': timezone.now().isoformat(), 'last_boot_time': timezone.now().isoformat(),
                'uptime_seconds': 50}}
        self.assertTrue(reconcile_restart_job(job, {'output': output}))
        intent.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_REPORTED)
        self.assertFalse(AgentJob.objects.filter(payload__restart_context__phase='execute').exists())

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_technician_approval_executes_only_after_approval(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            intent, inspect_job = self.create('technician_approval')
        inspect_job.status = AgentJob.STATUS_COMPLETED
        inspect_job.save(update_fields=['status'])
        output = {'schema_version': 1, 'action_id': 'windows_restart', 'action_version': 1,
            'intent_id': str(intent.pk), 'machine_id': self.endpoint.machine_id, 'phase': 'inspect',
            'state': 'observed', 'evidence': {'machine_id': self.endpoint.machine_id,
                'reboot_state': 'pending', 'session_state': 'users_present', 'sources': [],
                'sessions': [{'session_id': 4, 'user_sid': 'S-1-5-21-100', 'state': 'active'}],
                'collected_at': timezone.now().isoformat(), 'last_boot_time': timezone.now().isoformat(),
                'uptime_seconds': 900}}
        reconcile_restart_job(inspect_job, {'output': output})
        intent.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_PENDING_APPROVAL)
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            _approved, execute_job = approve_restart_intent(self.user, intent.pk, 'Approved synthetic maintenance')
        self.assertEqual(execute_job.payload['restart_context']['phase'], 'execute')
        self.assertEqual(execute_job.timeout_seconds, 120)
        self.assertEqual(EndpointRestartAttempt.objects.filter(intent=intent).count(), 2)
        invalid_result = {'output': {'schema_version': 1, 'action_id': 'windows_restart', 'action_version': 1,
            'intent_id': str(intent.pk), 'machine_id': self.endpoint.machine_id, 'phase': 'execute',
            'state': 'reboot_requested', 'evidence': {'machine_id': self.endpoint.machine_id,
                'requested_at': timezone.now().isoformat(), 'last_boot_time_before': timezone.now().isoformat(),
                'uptime_seconds_before': 500, 'force_apps_closed': False,
                'sessions': [{'session_id': 5, 'user_sid': 'S-1-5-21-new', 'state': 'active'}]}}}
        with self.assertRaisesRegex(ValueError, 'restart_session_set_changed'):
            _validate_agent_output(execute_job, invalid_result['output'])

    @patch('agents.restart_management.internal_capability', return_value=True)
    @patch('agents.restart_management.endpoint_allowed', return_value=(True, ''))
    def test_notify_defer_requires_delivered_response_and_preserves_session_snapshot(self, _capability, _endpoint_allowed):
        test_settings = SimpleNamespace(NIGHTOOWL_OPERATIONAL_ACTIONS_ENABLED=True,
            NIGHTOWL_WINDOWS_RESTART_ENABLED=True,
            NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)],
            NIGHTOWL_WINDOWS_RESTART_CONCURRENCY=5, NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True)
        with patch.dict(endpoint_allowed.__globals__, {'settings': test_settings}):
            intent, inspect_job = self.create('notify_defer')
            inspect_job.status = AgentJob.STATUS_COMPLETED
            inspect_job.save(update_fields=['status'])
            session = {'session_id': 4, 'user_sid': 'S-1-5-21-100', 'state': 'active'}
            inspect = {'output': {'schema_version': 1, 'action_id': 'windows_restart', 'action_version': 1,
                'intent_id': str(intent.pk), 'machine_id': self.endpoint.machine_id, 'phase': 'inspect',
                'state': 'observed', 'evidence': {'machine_id': self.endpoint.machine_id,
                    'reboot_state': 'pending', 'session_state': 'users_present', 'sessions': [session],
                    'sources': [], 'collected_at': timezone.now().isoformat(),
                    'last_boot_time': timezone.now().isoformat(), 'uptime_seconds': 100}}}
            reconcile_restart_job(inspect_job, inspect)
            notify_job = intent.attempts.select_related('job').order_by('-sequence').first().job
            notify_job.status = AgentJob.STATUS_COMPLETED
            notify_job.save(update_fields=['status'])
            deferred = {'output': {'schema_version': 1, 'action_id': 'windows_restart', 'action_version': 1,
                'intent_id': str(intent.pk), 'machine_id': self.endpoint.machine_id, 'phase': 'notify',
                'state': 'deferred', 'evidence': {'delivery': 'delivered', 'decision': 'defer',
                    'sessions': [{'session_id': 4, 'delivery': 'delivered'}], 'session_snapshot': [session]}}}
            reconcile_restart_job(notify_job, deferred)
            intent.refresh_from_db()
            self.assertEqual(intent.status, EndpointRestartIntent.STATUS_DEFERRED)
            self.assertEqual(intent.deferral_count, 1)
            self.assertEqual(intent.evidence['latest_sessions'], [session])

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_cancel_is_audited_and_cannot_undo_a_requested_restart(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            intent, _job = self.create()
        cancelled = cancel_restart_intent(self.user, intent.pk, 'Cancel synthetic request')
        self.assertEqual(cancelled.status, EndpointRestartIntent.STATUS_CANCELLED)
        self.assertTrue(AuditEvent.objects.filter(event_type='endpoint.restart.cancelled').exists())
        intent.status = EndpointRestartIntent.STATUS_AWAITING_RETURN
        intent.save(update_fields=['status'])
        with self.assertRaisesRegex(ValueError, 'already_requested'):
            cancel_restart_intent(self.user, intent.pk, 'Cannot undo system reboot')

    def test_reboot_requires_same_identity_new_boot_and_lower_uptime(self):
        requested = timezone.now()
        intent = EndpointRestartIntent.objects.create(endpoint=self.endpoint,
            machine_id_snapshot=self.endpoint.machine_id, request_id=uuid.uuid4(),
            actor=self.user, actor_snapshot=self.user.get_username(), mode='authorized_window',
            reason='Synthetic authorized maintenance', maintenance_authorized=True,
            status=EndpointRestartIntent.STATUS_AWAITING_RETURN, expires_at=requested + timedelta(days=1),
            reboot_requested_at=requested, baseline_last_boot_at=requested - timedelta(hours=2),
            baseline_uptime_seconds=7200)
        self.assertFalse(reconcile_restart_boot(self.endpoint, 'different-id', requested.isoformat(), 15))
        self.assertFalse(reconcile_restart_boot(self.endpoint, self.endpoint.machine_id,
            (requested - timedelta(minutes=1)).isoformat(), 15))
        self.assertFalse(reconcile_restart_boot(self.endpoint, self.endpoint.machine_id,
            (requested + timedelta(minutes=1)).isoformat(), 7200))
        self.assertTrue(reconcile_restart_boot(self.endpoint, self.endpoint.machine_id,
            (requested + timedelta(minutes=1)).isoformat(), 15))
        intent.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_CONFIRMED)
        self.assertEqual(intent.evidence['history'][-1]['source'], 'authenticated_inventory_collection')
        self.assertIsNone(intent.reconciliation_expires_at)

    def test_notice_grace_must_fit_window_and_frozen_deadline(self):
        from types import SimpleNamespace
        intent = SimpleNamespace(window_timezone='UTC', window_start=time(19, 0),
            window_end=time(23, 0), notice_minutes=15,
            expires_at=datetime(2026, 12, 4, 0, 0, tzinfo=dt_timezone.utc))
        self.assertFalse(_notice_fits_window(intent,
            datetime(2026, 12, 3, 22, 50, tzinfo=dt_timezone.utc)))
        self.assertTrue(_notice_fits_window(intent,
            datetime(2026, 12, 3, 20, 0, tzinfo=dt_timezone.utc)))
        intent.expires_at = datetime(2026, 12, 3, 20, 10, tzinfo=dt_timezone.utc)
        self.assertFalse(_notice_fits_window(intent,
            datetime(2026, 12, 3, 20, 0, tzinfo=dt_timezone.utc)))

    def test_awaiting_return_expires_to_inconclusive_without_reboot_retry(self):
        now = timezone.now()
        intent = EndpointRestartIntent.objects.create(endpoint=self.endpoint,
            machine_id_snapshot=self.endpoint.machine_id, request_id=uuid.uuid4(),
            actor=self.user, actor_snapshot=self.user.get_username(), mode='authorized_window',
            reason='Synthetic reconciliation expiry', maintenance_authorized=True,
            status=EndpointRestartIntent.STATUS_AWAITING_RETURN,
            expires_at=now - timedelta(days=1), reconciliation_expires_at=now - timedelta(seconds=1),
            reboot_requested_at=now - timedelta(days=1), baseline_last_boot_at=now - timedelta(days=2),
            baseline_uptime_seconds=172800)
        result = process_pending_restart_intents(now=now)
        intent.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_INCONCLUSIVE)
        self.assertEqual(intent.status_reason, 'restart_return_reconciliation_expired')
        self.assertEqual(result['processed'], 0)
        self.assertFalse(EndpointRestartIntent.objects.filter(endpoint=self.endpoint,
            status__in={EndpointRestartIntent.STATUS_AWAITING_RETURN,
                        EndpointRestartIntent.STATUS_REBOOT_REQUESTED}).exists())
        self.assertTrue(reconcile_restart_boot(self.endpoint, self.endpoint.machine_id,
            (now - timedelta(hours=23)).isoformat(), 600, observed_at=now + timedelta(minutes=1)))
        intent.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_CONFIRMED)
        self.assertIsNone(intent.reconciliation_expires_at)

    def test_restart_conflicts_ignore_completed_software_reboot_pending_and_resolved_agent_update(self):
        package = SoftwarePackageRecord.objects.create(friendly_name='Synthetic package',
            package_type=SoftwarePackageRecord.TYPE_MSI)
        campaign = SoftwareDeploymentCampaign.objects.create(request_id=uuid.uuid4(), package=package,
            package_snapshot={}, operation='install', operator=self.user, operator_snapshot={'username': self.user.username},
            target_selection_hash='synthetic', preflight_summary={}, scheduled_at=timezone.now(),
            offline_deadline_at=timezone.now() + timedelta(hours=1))
        SoftwareDeploymentTarget.objects.create(campaign=campaign, endpoint=self.endpoint,
            endpoint_uuid_snapshot=self.endpoint.pk, machine_id_snapshot=self.endpoint.machine_id,
            state=SoftwareDeploymentTarget.STATE_REBOOT_PENDING)

        expired_before_dispatch = AgentJob.objects.create(endpoint=self.endpoint,
            job_type=AgentJob.TYPE_UPDATE_AGENT, status=AgentJob.STATUS_EXPIRED)
        _assert_no_mutating_conflicts(self.endpoint)

        expired_before_dispatch.status = AgentJob.STATUS_TIMED_OUT
        expired_before_dispatch.dispatched_at = timezone.now()
        expired_before_dispatch.save(update_fields=['status', 'dispatched_at'])
        with self.assertRaisesRegex(ValueError, 'agent_update_reconciliation_required'):
            _assert_no_mutating_conflicts(self.endpoint)

        receipt_id = str(uuid.uuid4())
        expired_before_dispatch.status = AgentJob.STATUS_EXPIRED
        expired_before_dispatch.result_id = receipt_id
        expired_before_dispatch.result = {'status': 'expired', 'machine_id': self.endpoint.machine_id}
        expired_before_dispatch.result_received_at = timezone.now()
        expired_before_dispatch.save(update_fields=['status', 'result_id', 'result', 'result_received_at'])
        AgentJobResultReceipt.objects.create(result_id=receipt_id, job=expired_before_dispatch,
            endpoint=self.endpoint, payload_sha256='a' * 64, first_payload=expired_before_dispatch.result)
        _assert_no_mutating_conflicts(self.endpoint)

        SoftwareDeploymentTarget.objects.filter(campaign=campaign).update(
            state=SoftwareDeploymentTarget.STATE_INCONCLUSIVE)
        with self.assertRaisesRegex(ValueError, 'software_operation_reconciliation_required'):
            _assert_no_mutating_conflicts(self.endpoint)

    def test_reconciled_update_agent_with_conflicting_receipt_still_blocks_restart(self):
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_INTERRUPTED, dispatched_at=timezone.now(), result_received_at=timezone.now(),
            result_id=str(uuid.uuid4()), result={'status': 'completed', 'machine_id': self.endpoint.machine_id})
        AgentJobResultReceipt.objects.create(result_id=job.result_id, job=job, endpoint=self.endpoint,
            payload_sha256='b' * 64, first_payload=job.result, conflict_count=1,
            last_conflict_at=timezone.now())
        with self.assertRaisesRegex(ValueError, 'agent_update_reconciliation_required'):
            _assert_no_mutating_conflicts(self.endpoint)

    def test_reconciled_update_agent_result_releases_restart_conflict(self):
        AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_UPDATE_AGENT,
            status=AgentJob.STATUS_INTERRUPTED, dispatched_at=timezone.now(),
            result_received_at=timezone.now(), result_id=str(uuid.uuid4()),
            result={'status': 'rolled_back', 'machine_id': self.endpoint.machine_id})
        _assert_no_mutating_conflicts(self.endpoint)

    def test_execute_timeout_waits_for_authenticated_boot_reconciliation(self):
        requested = timezone.now()
        intent = EndpointRestartIntent.objects.create(endpoint=self.endpoint,
            machine_id_snapshot=self.endpoint.machine_id, request_id=uuid.uuid4(),
            actor=self.user, actor_snapshot=self.user.get_username(), mode='when_no_users',
            reason='Synthetic restart timeout', maintenance_authorized=True,
            status=EndpointRestartIntent.STATUS_QUEUED, expires_at=requested - timedelta(minutes=1),
            reboot_requested_at=requested, baseline_last_boot_at=requested - timedelta(hours=1),
            baseline_uptime_seconds=3600)
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            payload={'action_id': 'windows_restart', 'action_version': 1, 'parameters': {},
                'restart_context': {'intent_id': str(intent.pk), 'phase': 'execute', 'sequence': 1,
                    'machine_id': self.endpoint.machine_id, 'mode': intent.mode, 'actor': intent.actor_snapshot}},
            created_by=intent.actor_snapshot, correlation_id='synthetic-restart-timeout', timeout_seconds=120,
            status=AgentJob.STATUS_TIMED_OUT, error_code='JOB_TIMEOUT')
        attempt = EndpointRestartAttempt.objects.create(intent=intent, job=job, sequence=1, phase='execute')
        frozen_deadline = intent.expires_at
        self.assertTrue(reconcile_restart_job_failure(job))
        intent.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_AWAITING_RETURN)
        self.assertEqual(intent.expires_at, frozen_deadline)
        self.assertGreater(intent.reconciliation_expires_at, timezone.now())
        self.assertEqual(attempt.outcome, 'inconclusive')
        self.assertFalse(reconcile_restart_boot(self.endpoint, self.endpoint.machine_id,
            (requested - timedelta(minutes=2)).isoformat(), 15))
        self.assertTrue(reconcile_restart_boot(self.endpoint, self.endpoint.machine_id,
            (requested + timedelta(minutes=1)).isoformat(), 15))
        intent.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(intent.status, EndpointRestartIntent.STATUS_CONFIRMED)
        self.assertEqual(attempt.outcome, 'reboot_confirmed')

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_unknown_or_server_machine_type_is_not_restart_eligible(self, _capability):
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            snapshot = InventorySnapshot.objects.get(machine=self.endpoint)
            snapshot.raw_payload['collections']['system']['machine_type'] = 'server'
            snapshot.save(update_fields=['raw_payload'])
            with self.assertRaisesRegex(ValueError, 'protected_endpoint_type'):
                self.create()
            snapshot.raw_payload['collections']['system']['machine_type'] = 'unknown'
            snapshot.save(update_fields=['raw_payload'])
            with self.assertRaisesRegex(ValueError, 'protected_endpoint_type'):
                self.create()
            snapshot.raw_payload.pop('collections')
            snapshot.save(update_fields=['raw_payload'])
            with self.assertRaisesRegex(ValueError, 'machine_type_unconfirmed'):
                self.create()

    @patch('agents.restart_management.internal_capability', return_value=True)
    def test_catalog_uses_central_manual_access_and_keeps_automation_gate(self, _capability):
        self.assertIn('windows_restart', OPERATIONAL_ACTIONS)
        action = CURRENT_ACTIONS['windows_restart']
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ENABLED=False):
            manual = NativeActionCatalogView._availability(self.user, self.endpoint, action, 'manual')
            automation = NativeActionCatalogView._availability(self.user, self.endpoint, action, 'automation')
            self.assertTrue(manual['enabled'])
            self.assertEqual(automation, {'enabled': False, 'reason': 'restart_disabled'})
        with override_settings(NIGHTOWL_WINDOWS_RESTART_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            result = NativeActionCatalogView._availability(self.user, self.endpoint, action, 'automation')
            self.assertTrue(result['enabled'])
