"""Concurrent manual script materialization requires a disposable PostgreSQL database."""
import json
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import RequestFactory, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import force_authenticate

from .models import AgentMachine, AgentJob, InventorySnapshot
from .script_library import ApprovedScriptBatchExecuteView, capability, CATALOG
from .tests_script_library_support import ensure_approved_script_record

SCRIPT = CATALOG[('connectivity_dns', 2)]


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires isolated PostgreSQL row locks')
@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_APPROVED_SCRIPTS_ENABLED=True)
class ApprovedScriptBatchPostgresTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        ensure_approved_script_record(SCRIPT)
        self.operator = get_user_model().objects.create_superuser('script-concurrency', password='synthetic-only')
        self.endpoint, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-SCRIPT-PG', machine_id=str(uuid.uuid4()))
        InventorySnapshot.objects.create(machine=self.endpoint, hostname=self.endpoint.hostname,
            collected_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': self.endpoint.machine_id, 'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', capability(SCRIPT)]}})
        self.body = {'endpoint_ids': [str(self.endpoint.pk)], 'script': {'script_id': SCRIPT.script_id,
            'script_version': SCRIPT.version, 'sha256': SCRIPT.sha256, 'parameters': {'hostname': 'localhost'}}}
        self.path = '/api/agent/approved-scripts/execute/'

    def execute(self, key, barrier=None):
        close_old_connections()
        try:
            operator = get_user_model().objects.get(pk=self.operator.pk)
            request = RequestFactory().post(self.path, data=json.dumps(self.body), content_type='application/json',
                HTTP_IDEMPOTENCY_KEY=key)
            force_authenticate(request, user=operator)
            if barrier:
                barrier.wait(timeout=10)
            response = ApprovedScriptBatchExecuteView.as_view()(request)
            return response.status_code, response.data
        finally:
            close_old_connections()

    def test_concurrent_replay_materializes_one_job(self):
        barrier = threading.Barrier(2)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(lambda _: self.execute('script-concurrent-key-0001', barrier), range(2)))
        self.assertEqual(
            [status for status, _ in responses], [201, 201],
            f"Unexpected batch response codes: {[data.get('error') for _, data in responses]}",
        )
        self.assertEqual(responses[0][1], responses[1][1])
        self.assertEqual(AgentJob.objects.filter(endpoint=self.endpoint, job_type='operational_action').count(), 1)
