from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
import uuid
import json

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import AgentJob, AgentMachine, InventorySnapshot
from .operational_actions import create_action_job


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locking')
@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                   NIGHTOWL_WINDOWS_UPDATE_INSTALL_ENABLED=True)
class WindowsUpdateCreationConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.endpoint, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-WU-PG',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-wu-v1', last_seen_at=timezone.now())
        self.operator = get_user_model().objects.create_superuser('synthetic-wu-pg', password='synthetic-only')
        self.preview = AgentJob.objects.create(endpoint=self.endpoint, job_type='windows_update_scan',
            status=AgentJob.STATUS_COMPLETED, created_by=self.operator.get_username(), payload={},
            result_received_at=timezone.now(), result={'machine_id': self.endpoint.machine_id, 'output': {
                'machine_id': self.endpoint.machine_id, 'available_updates': [{
                    'update_id': '09093421-0123-4b98-8123-456789abcdef', 'revision': 2,
                    'category': 'security', 'title': 'Synthetic update', 'kb_ids': [], 'excluded': False}]}})
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=timezone.now(), received_at=timezone.now(),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'windows_update_install:1']}})
        self.payload = {'action_id': 'windows_update_install', 'action_version': 1, 'parameters': {
            'preview_job_id': str(self.preview.pk), 'selected_updates': [{
                'update_id': '09093421-0123-4b98-8123-456789abcdef', 'revision': 2, 'category': 'security'}],
            'confirm_install': True, 'reboot_behavior': 'report_only'}}
        self.request_id = str(uuid.uuid4())

    def test_same_request_id_creates_one_job_under_parallel_post(self):
        actor_id, endpoint_id, payload, request_id = self.operator.pk, self.endpoint.pk, self.payload, self.request_id
        barrier = Barrier(2)

        def create():
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=actor_id)
                barrier.wait(timeout=10)
                job = create_action_job(actor, endpoint_id, payload, request_id=request_id)
                return str(job.pk)
            finally:
                close_old_connections()

        with override_settings(NIGHTOWL_WINDOWS_UPDATE_INSTALL_ALLOWED_ENDPOINT_IDS=[str(endpoint_id)]):
            with ThreadPoolExecutor(max_workers=2) as pool:
                ids = list(pool.map(lambda _: create(), range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(AgentJob.objects.filter(endpoint=self.endpoint,
            job_type='operational_action', correlation_id=request_id).count(), 1)

    def test_same_preview_request_is_serialized_by_endpoint_lock(self):
        actor_id, endpoint_id = self.operator.pk, self.endpoint.pk
        request_id = str(uuid.uuid4())
        barrier = Barrier(2)

        def post_preview():
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=actor_id)
                client = Client()
                client.force_login(actor)
                barrier.wait(timeout=10)
                response = client.post(reverse('windows-update', args=[endpoint_id]),
                    data=json.dumps({'action': 'preview', 'request_id': request_id}),
                    content_type='application/json')
                return response.status_code, response.json()['job_id']
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: post_preview(), range(2)))
        self.assertEqual(responses[0][0], 202)
        self.assertEqual(responses[1][0], 200)
        self.assertEqual(responses[0][1], responses[1][1])
        self.assertEqual(AgentJob.objects.filter(endpoint=self.endpoint,
            job_type='windows_update_scan', correlation_id=request_id).count(), 1)
