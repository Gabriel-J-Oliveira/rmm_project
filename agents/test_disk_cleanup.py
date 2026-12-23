import uuid
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from .disk_cleanup import (_invalid_timestamp, normalize_parameters, preview_digest,
                           unresolved_job, validate_preview_binding, validate_result)
from .models import AgentJob, AgentMachine, InventorySnapshot
from .job_progress import sanitize_job_value


def add_heartbeat(endpoint):
    InventorySnapshot.objects.create(
        machine=endpoint, collected_at=timezone.now(), received_at=timezone.now(),
        raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                     'agent_version': endpoint.agent_version,
                     'agent': {'capabilities': ['jobs_protocol_v2', 'disk_cleanup:1']}})


class DiskCleanupContractTests(TestCase):
    def test_timestamp_validation_requires_parseable_utc_timestamp(self):
        self.assertFalse(_invalid_timestamp('2026-01-01T00:00:00.0000000Z'))
        self.assertTrue(_invalid_timestamp('not-a-timestamp'))
        self.assertTrue(_invalid_timestamp('2026-01-01T00:00:00'))

    def setUp(self):
        self.endpoint, token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-CLEANUP', machine_id=str(uuid.uuid4()), last_seen_at=timezone.now())
        self.agent_client = Client(HTTP_AUTHORIZATION='Bearer ' + token)
        self.endpoint.agent_version = 'synthetic-1'
        self.endpoint.save(update_fields=['agent_version'])
        self.user = get_user_model().objects.create_superuser('synthetic-cleanup', password='synthetic-only')
        add_heartbeat(self.endpoint)
        self.client.force_login(self.user)

    @staticmethod
    def parameters(**changes):
        return normalize_parameters({'mode': 'preview', 'categories': ['windows_temp'],
            'min_age_days': 15, 'max_bytes': 1048576, 'volume': 'C:', **changes}, mode='preview')

    def make_preview(self, *, owner=None):
        params = self.parameters()
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            created_by=owner or self.user.get_username(), status=AgentJob.STATUS_COMPLETED,
            payload={'action_id': 'disk_cleanup', 'action_version': 1, 'parameters': params},
            result_received_at=timezone.now())
        row = {'item_id': 'a' * 64, 'category': 'windows_temp', 'size_bytes': 100,
               'last_write_utc': '2026-01-01T00:00:00.0000000Z'}
        output = {'schema_version': 1, 'action_id': 'disk_cleanup', 'action_version': 1,
            'mode': 'preview', 'machine_id': self.endpoint.machine_id, 'volume': 'C:',
            'preview_sha256': preview_digest(self.endpoint, job.pk, params, [row]),
            'preview_job_id': '', 'items': [row], 'criteria': params,
            'estimated_bytes_by_category': {'windows_temp': 100},
            'eligible_count_by_category': {'windows_temp': 1},
            'skipped_by_category_reason': {}, 'scan_limited': False, 'discovery_status': 'complete',
            'category_status': {'windows_temp': 'eligible'},
            'free_space_before_bytes': 1000}
        job.result = {'machine_id': self.endpoint.machine_id, 'output': output}
        job.save(update_fields=['result'])
        validate_result(job, output)
        return job, row, output

    def test_closed_parameters_reject_arbitrary_paths_categories_and_limits(self):
        for values in ({'volume': 'C:\\Temp'}, {'categories': ['windows_update_cache']},
                       {'min_age_days': 0}, {'max_bytes': 10 * 1024 ** 3 + 1}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                self.parameters(**values)

    def test_execute_manifest_cannot_exceed_selected_byte_limit_or_categories(self):
        preview_id = str(uuid.uuid4())
        base = {'mode': 'execute', 'categories': ['windows_temp'], 'min_age_days': 15,
            'max_bytes': 100, 'volume': 'C:', 'preview_job_id': preview_id,
            'preview_sha256': 'a' * 64, 'confirm_cleanup': True}
        with self.assertRaisesRegex(ValueError, 'invalid_confirmation'):
            normalize_parameters({**base, 'items': [
                {'item_id': 'a' * 64, 'category': 'windows_temp', 'size_bytes': 101,
                 'last_write_utc': '2026-01-01T00:00:00Z'}]}, mode='execute')
        with self.assertRaisesRegex(ValueError, 'invalid_confirmation'):
            normalize_parameters({**base, 'items': [
                {'item_id': 'a' * 64, 'category': 'user_temp', 'size_bytes': 10,
                 'last_write_utc': '2026-01-01T00:00:00Z'}]}, mode='execute')

    def test_preview_distinguishes_empty_inaccessible_and_incomplete_categories(self):
        preview, _, output = self.make_preview()
        output['category_status'] = {'windows_temp': 'root_inaccessible'}
        with self.assertRaisesRegex(ValueError, 'result_invalid'):
            validate_result(preview, output)
        output['category_status'] = {'windows_temp': 'eligible'}
        output['discovery_status'] = 'incomplete'
        validate_result(preview, output)

    def test_preview_manifest_over_one_hundred_items_survives_result_sanitization(self):
        params = self.parameters(max_bytes=1024 * 1024)
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            created_by=self.user.get_username(), status=AgentJob.STATUS_COMPLETED,
            payload={'action_id': 'disk_cleanup', 'action_version': 1, 'parameters': params},
            result_received_at=timezone.now())
        rows = [{'item_id': f'{index:064x}', 'category': 'windows_temp', 'size_bytes': 1024,
                 'last_write_utc': '2026-01-01T00:00:00.0000000Z'} for index in range(138)]
        output = {'schema_version': 1, 'action_id': 'disk_cleanup', 'action_version': 1,
            'mode': 'preview', 'machine_id': self.endpoint.machine_id, 'volume': 'C:',
            'preview_sha256': preview_digest(self.endpoint, job.pk, params, rows),
            'preview_job_id': '', 'items': rows, 'criteria': params,
            'estimated_bytes_by_category': {'windows_temp': 138 * 1024},
            'eligible_count_by_category': {'windows_temp': 138}, 'skipped_by_category_reason': {},
            'scan_limited': False, 'discovery_status': 'complete',
            'category_status': {'windows_temp': 'eligible'}, 'free_space_before_bytes': 10 * 1024 ** 3}
        sanitized = sanitize_job_value({'result': {'machine_id': self.endpoint.machine_id, 'output': output}},
                                       max_list_items=200)['result']['output']
        self.assertEqual(len(sanitized['items']), 138)
        validate_result(job, sanitized)

    def test_execute_result_recomputes_digest_and_rejects_incoherent_partial(self):
        preview, row, preview_output = self.make_preview()
        params = {'mode': 'execute', 'categories': ['windows_temp'], 'min_age_days': 15,
            'max_bytes': 1048576, 'volume': 'C:', 'preview_job_id': str(preview.pk),
            'preview_sha256': preview_output['preview_sha256'], 'items': [row], 'confirm_cleanup': True}
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            created_by=self.user.get_username(), payload={'action_id': 'disk_cleanup', 'parameters': params})
        output = {'schema_version': 1, 'action_id': 'disk_cleanup', 'action_version': 1,
            'mode': 'execute', 'machine_id': self.endpoint.machine_id, 'volume': 'C:',
            'preview_sha256': preview_output['preview_sha256'], 'preview_job_id': str(preview.pk),
            'items': [{**row, 'status': 'removed', 'reason': ''}], 'status': 'completed',
            'execution_state': 'completed', 'confirm_cleanup': True,
            'counts_by_category': {'windows_temp': 1}, 'eligible_count_by_category': {'windows_temp': 1},
            'removed_bytes_by_category': {'windows_temp': 100}, 'skipped_by_reason': {},
            'discovery_skipped_by_category_reason': {}, 'scan_limited': False,
            'discovery_status': 'complete', 'category_status': {'windows_temp': 'eligible'},
            'free_space_before_bytes': 1000, 'free_space_after_bytes': 1100,
            'bytes_removed': 100, 'free_space_delta_bytes': 100, 'policy_condition': None}
        validate_result(job, output)
        output['preview_sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'result_mismatch'):
            validate_result(job, output)
        output['preview_sha256'] = preview_output['preview_sha256']
        output['status'] = 'partial'
        output['execution_state'] = 'cancelled_after_partial'
        with self.assertRaisesRegex(ValueError, 'result_invalid'):
            validate_result(job, output)

    def test_cancelled_after_partial_preserves_removed_and_pending_manifest_rows(self):
        preview_id = str(uuid.uuid4())
        rows = [
            {'item_id': 'a' * 64, 'category': 'windows_temp', 'size_bytes': 100,
             'last_write_utc': '2026-01-01T00:00:00.0000000Z'},
            {'item_id': 'b' * 64, 'category': 'windows_temp', 'size_bytes': 200,
             'last_write_utc': '2026-01-02T00:00:00.0000000Z'}]
        preview_parameters = {'mode': 'preview', 'categories': ['windows_temp'], 'min_age_days': 15,
            'max_bytes': 1048576, 'volume': 'C:'}
        digest = preview_digest(self.endpoint, preview_id, preview_parameters, rows)
        params = {**preview_parameters, 'mode': 'execute', 'preview_job_id': preview_id,
            'preview_sha256': digest, 'items': rows, 'confirm_cleanup': True}
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            created_by=self.user.get_username(), payload={'action_id': 'disk_cleanup', 'parameters': params})
        output = {'schema_version': 1, 'action_id': 'disk_cleanup', 'action_version': 1,
            'mode': 'execute', 'machine_id': self.endpoint.machine_id, 'volume': 'C:',
            'preview_sha256': digest, 'preview_job_id': preview_id,
            'items': [{**rows[0], 'status': 'removed', 'reason': ''},
                      {**rows[1], 'status': 'skipped', 'reason': 'cancelled'}],
            'status': 'partial', 'execution_state': 'cancelled_after_partial', 'confirm_cleanup': True,
            'counts_by_category': {'windows_temp': 2}, 'eligible_count_by_category': {'windows_temp': 2},
            'removed_bytes_by_category': {'windows_temp': 100}, 'skipped_by_reason': {'cancelled': 1},
            'discovery_skipped_by_category_reason': {}, 'scan_limited': False,
            'discovery_status': 'complete', 'category_status': {'windows_temp': 'eligible'},
            'free_space_before_bytes': 1000, 'free_space_after_bytes': 1100,
            'bytes_removed': 100, 'free_space_delta_bytes': 100, 'policy_condition': None}
        validate_result(job, output)

    def test_preview_digest_binds_endpoint_job_parameters_and_items(self):
        params = self.parameters()
        item = {'item_id': 'a' * 64}
        baseline = preview_digest(self.endpoint, uuid.uuid4(), params, [item])
        self.assertNotEqual(baseline, preview_digest(
            SimpleNamespace(machine_id='different'), uuid.uuid4(), params, [item]))
        self.assertEqual(len(baseline), 64)

    def test_preview_binding_requires_same_endpoint_operator_and_exact_manifest(self):
        preview, row, output = self.make_preview()
        execute = {'mode': 'execute', 'categories': ['windows_temp'], 'min_age_days': 15,
            'max_bytes': 1048576, 'volume': 'C:', 'preview_job_id': str(preview.pk),
            'preview_sha256': output['preview_sha256'], 'items': [row], 'confirm_cleanup': True}
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            created_by=self.user.get_username(), payload={'action_id': 'disk_cleanup',
                'action_version': 1, 'parameters': execute})
        matched, _ = validate_preview_binding(job)
        self.assertEqual(matched.pk, preview.pk)
        job.created_by = 'different-operator'
        with self.assertRaisesRegex(ValueError, 'preview_stale_or_unconfirmed'):
            validate_preview_binding(job)

    def test_result_unknown_is_valid_evidence_but_remains_a_mutation_barrier(self):
        params = {'mode': 'policy', 'categories': ['windows_temp'], 'min_age_days': 15,
                  'max_bytes': 1048576, 'volume': 'C:'}
        job = AgentJob.objects.create(endpoint=self.endpoint, job_type=AgentJob.TYPE_OPERATIONAL_ACTION,
            created_by='policy', dispatched_at=timezone.now(), status=AgentJob.STATUS_COMPLETED,
            payload={'action_id': 'disk_cleanup', 'action_version': 1, 'parameters': params,
                     'policy_context': {}})
        output = {'schema_version': 1, 'action_id': 'disk_cleanup', 'action_version': 1,
            'mode': 'policy', 'machine_id': self.endpoint.machine_id, 'volume': 'C:',
            'preview_sha256': preview_digest(self.endpoint, job.pk, params, []),
            'preview_job_id': str(job.pk), 'items': [],
            'status': 'result_unknown', 'confirm_cleanup': False,
            'execution_state': 'result_unknown',
            'counts_by_category': {'windows_temp': 0}, 'eligible_count_by_category': {'windows_temp': 0},
            'removed_bytes_by_category': {'windows_temp': 0}, 'skipped_by_reason': {},
            'discovery_skipped_by_category_reason': {}, 'scan_limited': False,
            'discovery_status': 'complete', 'category_status': {'windows_temp': 'empty'},
            'free_space_before_bytes': 1000, 'free_space_after_bytes': 1000,
            'bytes_removed': 0, 'free_space_delta_bytes': 0,
            'policy_condition': {'state': 'met', 'operator': 'all', 'rules': []}}
        job.result = {'machine_id': self.endpoint.machine_id, 'output': output}
        validate_result(job, output)
        self.assertEqual(unresolved_job(self.endpoint), job)
        inconsistent = dict(output, discovery_status='not_run_condition', category_status={'windows_temp': 'not_evaluated'})
        with self.assertRaisesRegex(ValueError, 'result_invalid'):
            validate_result(job, inconsistent)

    @override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
        NIGHTOWL_DISK_CLEANUP_ENABLED=True, NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS=[])
    def test_api_requires_central_operator_and_no_endpoint_allowlist(self):
        url = reverse('disk-cleanup', args=[self.endpoint.pk])
        self.assertTrue(self.client.get(url).json()['enabled'])
        self.assertTrue(self.client.get(url).json()['can_execute'])
        body = {'action': 'preview', 'request_id': str(uuid.uuid4()),
            'parameters': {'categories': ['windows_temp'], 'min_age_days': 15,
                'max_bytes': 1048576, 'volume': 'C:'}}
        response = self.client.post(url, body, content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        self.assertEqual(AgentJob.objects.filter(payload__action_id='disk_cleanup').count(), 1)
        duplicate = self.client.post(url, body, content_type='application/json')
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(AgentJob.objects.filter(payload__action_id='disk_cleanup').count(), 1)
        history = self.client.get(url).json()['history']
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]['mode'], 'preview')
        self.assertNotIn('payload', history[0])

    def test_legacy_job_permission_without_central_permission_is_denied(self):
        user = get_user_model().objects.create_user('cleanup-legacy-job-user', is_staff=True)
        user.user_permissions.add(*__import__('django.contrib.auth.models', fromlist=['Permission'])
            .Permission.objects.filter(content_type__app_label='agents', codename__in=['add_agentjob', 'view_agentmachine']))
        self.client.force_login(user)
        response = self.client.get(reverse('disk-cleanup', args=[self.endpoint.pk]))
        self.assertEqual(response.status_code, 403)

    @override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
        NIGHTOWL_DISK_CLEANUP_ENABLED=True, NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS=[])
    def test_execute_requires_confirmation_permission_and_fresh_preview(self):
        preview, _, output = self.make_preview()
        url = reverse('disk-cleanup', args=[self.endpoint.pk])
        body = {'action': 'execute', 'request_id': str(uuid.uuid4()),
            'preview_job_id': str(preview.pk), 'preview_sha256': output['preview_sha256'],
            'confirm_cleanup': True}
        response = self.client.post(url, body, content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        job = AgentJob.objects.exclude(pk=preview.pk).get()
        self.assertEqual(job.payload['parameters']['items'], output['items'])
        self.assertEqual(job.payload['parameters']['preview_job_id'], str(preview.pk))

    @override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
        NIGHTOWL_DISK_CLEANUP_ENABLED=True, NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS=[])
    def test_execute_post_creates_and_completes_the_bound_job(self):
        preview, row, preview_output = self.make_preview()
        url = reverse('disk-cleanup', args=[self.endpoint.pk])
        response = self.client.post(url, {'action': 'execute', 'request_id': str(uuid.uuid4()),
            'preview_job_id': str(preview.pk), 'preview_sha256': preview_output['preview_sha256'],
            'confirm_cleanup': True}, content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        job_id = response.json()['job_id']
        job = AgentJob.objects.get(pk=job_id)
        self.assertEqual(job.payload['parameters']['preview_job_id'], str(preview.pk))
        delivered = self.agent_client.get(reverse('agent-jobs-pull'),
            HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs']
        self.assertEqual([item['id'] for item in delivered], [str(job.pk)])

        output = {'schema_version': 1, 'action_id': 'disk_cleanup', 'action_version': 1,
            'mode': 'execute', 'machine_id': self.endpoint.machine_id, 'volume': 'C:',
            'preview_sha256': preview_output['preview_sha256'], 'preview_job_id': str(preview.pk),
            'items': [{**row, 'status': 'removed', 'reason': ''}], 'status': 'completed',
            'execution_state': 'completed', 'confirm_cleanup': True,
            'counts_by_category': {'windows_temp': 1}, 'eligible_count_by_category': {'windows_temp': 1},
            'removed_bytes_by_category': {'windows_temp': row['size_bytes']}, 'skipped_by_reason': {},
            'discovery_skipped_by_category_reason': {}, 'scan_limited': False,
            'discovery_status': 'complete', 'category_status': {'windows_temp': 'eligible'},
            'free_space_before_bytes': 1000, 'free_space_after_bytes': 1100,
            'bytes_removed': row['size_bytes'], 'free_space_delta_bytes': 100,
            'policy_condition': None}
        result = {'job_id': str(job.pk), 'machine_id': self.endpoint.machine_id, 'status': 'completed',
            'result_id': str(uuid.uuid4()), 'result': {'machine_id': self.endpoint.machine_id, 'output': output}}
        completed = self.agent_client.post(reverse('agent-jobs-result'), result,
            content_type='application/json', HTTP_IDEMPOTENCY_KEY=result['result_id'])
        self.assertEqual(completed.status_code, 200, completed.content)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.result['output']['preview_job_id'], str(preview.pk))
        self.assertEqual(job.result['output']['status'], 'completed')


@skipUnlessDBFeature('has_select_for_update')
class DiskCleanupPostgreSQLConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_same_request_id_creates_one_preview_job_under_concurrent_requests(self):
        endpoint, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-CLEANUP-PG', machine_id=str(uuid.uuid4()), last_seen_at=timezone.now())
        endpoint.agent_version = 'synthetic-1'
        endpoint.save(update_fields=['agent_version'])
        InventorySnapshot.objects.create(machine=endpoint, collected_at=timezone.now(), received_at=timezone.now(),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'disk_cleanup:1']}})
        user = get_user_model().objects.create_superuser('synthetic-cleanup-pg', password='synthetic-only')
        request_id = str(uuid.uuid4())
        payload = {'action_id': 'disk_cleanup', 'action_version': 1, 'parameters': {
            'mode': 'preview', 'categories': ['windows_temp'], 'min_age_days': 15,
            'max_bytes': 1048576, 'volume': 'C:'}}
        barrier = Barrier(2)

        def create():
            close_old_connections()
            try:
                from .operational_actions import create_action_job
                current_user = get_user_model().objects.get(pk=user.pk)
                barrier.wait(timeout=10)
                return str(create_action_job(current_user, endpoint.pk, payload, request_id=request_id).pk)
            finally:
                close_old_connections()

        with self.settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                           NIGHTOWL_DISK_CLEANUP_ENABLED=True,
                           NIGHTOWL_DISK_CLEANUP_ALLOWED_ENDPOINT_IDS=[str(endpoint.pk)]):
            with ThreadPoolExecutor(max_workers=2) as pool:
                ids = list(pool.map(lambda _: create(), range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(AgentJob.objects.filter(endpoint=endpoint, correlation_id=request_id,
            payload__action_id='disk_cleanup').count(), 1)
