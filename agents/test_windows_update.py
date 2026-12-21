import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import AgentJob, AgentJobResultReceipt, AgentMachine, InventorySnapshot
from .windows_update import (preview_digest, preview_updates, validate_install_parameters,
                             validate_install_result, validate_policy_context)


def heartbeat(endpoint, capabilities=None):
    return InventorySnapshot.objects.create(
        machine=endpoint, collected_at=timezone.now(), received_at=timezone.now(),
        raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                     'agent_version': endpoint.agent_version,
                     'agent': {'capabilities': capabilities or ['jobs_protocol_v2', 'windows_update_install:1']}})


@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                   NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                   NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[])
class WindowsUpdateContractTests(TestCase):
    def setUp(self):
        self.endpoint, self.token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-WU', machine_id=str(uuid.uuid4()), last_seen_at=timezone.now())
        self.user = get_user_model().objects.create_superuser('synthetic-wu', password='synthetic-only')
        self.client.force_login(self.user)
        heartbeat(self.endpoint)
        self.url = reverse('windows-update', args=[self.endpoint.pk])

    def preview_job(self, *, owner=None, age=timedelta(minutes=1)):
        row = {'update_id': str(uuid.uuid4()), 'revision': 3, 'category': 'security',
               'title': 'Synthetic security update', 'kb_ids': ['KB1234567'], 'excluded': False}
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type='windows_update_scan',
            payload={}, created_by=owner or self.user.get_username(), status=AgentJob.STATUS_COMPLETED,
            result={'machine_id': self.endpoint.machine_id,
                    'output': {'machine_id': self.endpoint.machine_id, 'available_updates': [row]}},
            result_received_at=timezone.now() - age)
        return job, row

    def test_manual_contract_requires_exact_preview_selection_and_confirmation(self):
        preview, row = self.preview_job()
        value = {'preview_job_id': str(preview.pk), 'selected_updates': [
            {'update_id': row['update_id'], 'revision': row['revision'], 'category': row['category']}],
            'confirm_install': True, 'reboot_behavior': 'report_only'}
        self.assertEqual(validate_install_parameters(value)['selected_updates'][0]['category'], 'security')
        self.assertEqual(preview_updates(preview)[row['update_id']]['revision'], 3)
        for bad in (
            {**value, 'confirm_install': False},
            {**value, 'reboot_behavior': 'restart'},
            {**value, 'selected_updates': value['selected_updates'] * 2},
            {**value, 'selected_updates': [{'update_id': row['update_id'], 'revision': 3, 'category': 'driver'}]},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_install_parameters(bad)

    def test_manual_preview_is_identity_bound_fresh_and_not_shareable(self):
        preview, row = self.preview_job()
        stale, _ = self.preview_job(age=timedelta(hours=1))
        self.assertEqual(preview_updates(preview)[row['update_id']]['category'], 'security')
        with self.assertRaisesRegex(ValueError, 'stale_or_unconfirmed'):
            preview_updates(stale)
        other, _ = self.preview_job(owner='other-operator')
        from .windows_update import validate_preview_binding
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            with self.assertRaisesRegex(ValueError, 'not_owned'):
                validate_preview_binding(self.endpoint, {
                    'preview_job_id': str(other.pk),
                    'selected_updates': [{'update_id': row['update_id'], 'revision': 3, 'category': 'security'}],
                    'confirm_install': True, 'reboot_behavior': 'report_only'}, actor_name=self.user.get_username())

    @override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                       NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True)
    def test_endpoint_api_preview_and_manual_install_are_gated_and_audited(self):
        gate = self.client.get(self.url).json()
        self.assertTrue(gate['install_enabled'])
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[]):
            gate = self.client.get(self.url).json()
            self.assertTrue(gate['install_enabled'])
            self.assertTrue(gate['install_capability'])
            preview_response = self.client.post(self.url,
                {'action': 'preview', 'request_id': str(uuid.uuid4())}, content_type='application/json')
            self.assertEqual(preview_response.status_code, 202)
            self.assertEqual(AgentJob.objects.filter(job_type='windows_update_scan').count(), 1)

    def test_manual_install_revalidates_preview_hash_and_creates_audited_action_job(self):
        preview, row = self.preview_job()
        digest_rows = list(preview_updates(preview).values())
        body = {'action': 'install', 'request_id': str(uuid.uuid4()),
            'preview_job_id': str(preview.pk), 'preview_sha256': preview_digest(digest_rows),
            'selected_updates': [{'update_id': row['update_id'], 'revision': row['revision'],
                                  'category': row['category']}], 'confirm_install': True}
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            response = self.client.post(self.url, body, content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        job = AgentJob.objects.get(job_type='operational_action')
        self.assertEqual(job.payload['action_id'], 'windows_update_install')
        self.assertEqual(job.payload['parameters']['selected_updates'][0]['category'], 'security')
        from .models import AuditEvent
        self.assertTrue(AuditEvent.objects.filter(event_type='job.created', endpoint=self.endpoint,
            metadata__job_id=str(job.pk)).exists())

    def test_install_result_binds_identity_selection_and_per_update_state(self):
        preview, row = self.preview_job()
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type='operational_action',
            created_by=self.user.get_username(), payload={'action_id': 'windows_update_install',
                'action_version': 1, 'parameters': {'preview_job_id': str(preview.pk),
                    'selected_updates': [{'update_id': row['update_id'], 'revision': 3,
                                          'category': 'security'}],
                    'confirm_install': True, 'reboot_behavior': 'report_only'}})
        validate_install_result(job, {'schema_version': 1, 'action_id': 'windows_update_install',
            'action_version': 1, 'success': True, 'machine_id': self.endpoint.machine_id,
            'preview_job_id': str(preview.pk), 'selection_state': 'updates_selected',
            'updates': [{'update_id': row['update_id'],
                'revision': 3, 'category': 'security', 'status': 'installed_verified', 'hresult': ''}],
            'reboot_pending': False, 'reboot_pending_reasons': [], 'policy_condition': None})
        with self.assertRaisesRegex(ValueError, 'identity|mismatch|invalid'):
            validate_install_result(job, {'schema_version': 1, 'action_id': 'windows_update_install',
                'action_version': 1, 'success': True, 'machine_id': 'different',
                'preview_job_id': str(preview.pk), 'selection_state': 'updates_selected',
                'updates': [], 'reboot_pending': False,
                'reboot_pending_reasons': [], 'policy_condition': None})

    def test_long_install_result_remains_bound_to_its_original_preview(self):
        preview, row = self.preview_job()
        install_created = timezone.now()
        preview.result_received_at = install_created - timedelta(minutes=1)
        preview.save(update_fields=['result_received_at'])
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type='operational_action',
            created_by=self.user.get_username(), created_at=install_created,
            payload={'action_id': 'windows_update_install', 'action_version': 1,
                'parameters': {'preview_job_id': str(preview.pk),
                    'selected_updates': [{'update_id': row['update_id'], 'revision': 3,
                                          'category': 'security'}],
                    'confirm_install': True, 'reboot_behavior': 'report_only'}})
        preview.result_received_at = install_created - timedelta(hours=3)
        preview.save(update_fields=['result_received_at'])
        validate_install_result(job, {'schema_version': 1, 'action_id': 'windows_update_install',
            'action_version': 1, 'success': True, 'machine_id': self.endpoint.machine_id,
            'preview_job_id': str(preview.pk), 'selection_state': 'updates_selected',
            'updates': [{'update_id': row['update_id'], 'revision': 3, 'category': 'security',
                         'status': 'installed_verified', 'hresult': ''}],
            'reboot_pending': False, 'reboot_pending_reasons': [], 'policy_condition': None})

    def test_policy_ack_after_window_and_flag_revocation_remains_valid(self):
        from .execution_policies import run_execution_policy, save_execution_policy
        from .models import AutomationOccurrence
        now = timezone.now()
        with self.settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True,
                           NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            policy, definition, _ = save_execution_policy(self.user, {
                'name': 'Synthetic WU expiry ACK', 'description': 'test only',
                'action_id': 'windows_update_install', 'action_version': 1,
                'parameters': {'selection_mode': 'categories', 'categories': ['security'],
                               'reboot_behavior': 'report_only'},
                'endpoint_ids': [str(self.endpoint.pk)], 'trigger': 'manual',
                'timezone': 'UTC', 'window_seconds': 900,
                'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 1,
                'offline_policy': 'wait', 'condition_handling': 'wait'}, now=now)
            created = run_execution_policy(self.user, policy.pk, definition.revision,
                                           str(uuid.uuid4()), now)[0]
        job = AgentJob.objects.get(pk=created['job_id'])
        occurrence = AutomationOccurrence.objects.get(pk=created['id'])
        expired_at = timezone.now() - timedelta(seconds=1)
        context = job.payload['policy_context']
        context['expires_at'] = expired_at.isoformat()
        job.payload['policy_context'] = context
        job.status = AgentJob.STATUS_TIMED_OUT
        job.dispatched_at = expired_at
        job.started_at = expired_at
        job.save(update_fields=['payload', 'status', 'dispatched_at', 'started_at'])
        occurrence.expires_at = expired_at
        occurrence.save(update_fields=['expires_at'])
        result = {'machine_id': self.endpoint.machine_id, 'output': {
            'schema_version': 1, 'action_id': 'windows_update_install', 'action_version': 1,
            'success': True, 'machine_id': self.endpoint.machine_id, 'preview_job_id': '',
            'selection_state': 'updates_selected', 'updates': [], 'reboot_pending': False,
            'reboot_pending_reasons': [], 'policy_condition': {
                'state': 'indeterminate', 'reason': 'policy_window_expired',
                'evaluated_at': timezone.now().isoformat(), 'operator': 'all', 'rules': []}}}
        payload = {'job_id': str(job.pk), 'status': 'completed', 'machine_id': self.endpoint.machine_id,
                   'result': result, 'finished_at': timezone.now().isoformat()}
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=False,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=False,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[]):
            response = self.client.post(reverse('agent-jobs-result'), payload,
                content_type='application/json', HTTP_AUTHORIZATION=f'Bearer {self.token}',
                HTTP_IDEMPOTENCY_KEY=str(uuid.uuid4()))
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        occurrence.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual((occurrence.status, occurrence.reason), ('expired', 'local_condition_indeterminate'))
        self.assertEqual(AgentJobResultReceipt.objects.filter(job=job).count(), 1)

    def test_unreconciled_install_blocks_manual_creation_until_clean_late_receipt(self):
        from .operational_actions import create_action_job
        from .windows_update import windows_update_unreconciled_job
        preview, row = self.preview_job()
        now = timezone.now()
        old = AgentJob.objects.create(endpoint=self.endpoint, job_type='operational_action',
            created_by=self.user.get_username(), payload={'action_id': 'windows_update_install',
                'action_version': 1, 'parameters': {'preview_job_id': str(preview.pk),
                    'selected_updates': [{'update_id': row['update_id'], 'revision': row['revision'],
                                          'category': row['category']}],
                    'confirm_install': True, 'reboot_behavior': 'report_only'}},
            status=AgentJob.STATUS_TIMED_OUT, dispatched_at=now, started_at=now)
        new_payload = {'action_id': 'windows_update_install', 'action_version': 1,
            'parameters': {'preview_job_id': str(preview.pk),
                'selected_updates': [{'update_id': row['update_id'], 'revision': row['revision'],
                                      'category': row['category']}],
                'confirm_install': True, 'reboot_behavior': 'report_only'}}
        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True,
                           NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(self.endpoint.pk)]):
            with self.assertRaisesMessage(ValueError, 'windows_update_result_reconciliation_required'):
                create_action_job(self.user, self.endpoint.pk, new_payload, request_id=str(uuid.uuid4()))
        self.assertEqual(windows_update_unreconciled_job(self.endpoint).pk, old.pk)
        output = {'schema_version': 1, 'action_id': 'windows_update_install', 'action_version': 1,
            'success': True, 'machine_id': self.endpoint.machine_id, 'preview_job_id': str(preview.pk),
            'selection_state': 'updates_selected', 'updates': [{'update_id': row['update_id'],
                'revision': row['revision'], 'category': row['category'],
                'status': 'installed_verified', 'hresult': ''}], 'reboot_pending': False,
            'reboot_pending_reasons': [], 'policy_condition': None}
        AgentJobResultReceipt.objects.create(result_id=str(uuid.uuid4()), job=old, endpoint=self.endpoint,
            payload_sha256='a' * 64, first_payload={'status': 'completed', 'result': {
                'machine_id': self.endpoint.machine_id, 'output': output}})
        self.assertIsNone(windows_update_unreconciled_job(self.endpoint))
        AgentJobResultReceipt.objects.filter(job=old).update(conflict_count=1, last_conflict_at=timezone.now())
        self.assertEqual(windows_update_unreconciled_job(self.endpoint).pk, old.pk)

    def test_policy_context_is_closed_versioned_and_bounded(self):
        context = {'occurrence_id': str(uuid.uuid4()), 'revision': 4,
            'expires_at': (timezone.now() + timedelta(minutes=10)).isoformat(),
            'conditions': {'operator': 'all', 'rules': [{'signal': 'inventory.disk_min_free_percent',
                'comparator': 'gte', 'value': 15}]}, 'condition_handling': 'wait'}
        self.assertEqual(validate_policy_context(context)['revision'], 4)
        bad = {**context, 'unexpected': True}
        with self.assertRaisesRegex(ValueError, 'policy_context'):
            validate_policy_context(bad)
