import json
import os
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.conf import settings
from django.test import Client, LiveServerTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .internal_jobs import create_internal_job, validate_internal_completion, validate_internal_payload
from .models import AgentJob, AgentMachine, InventorySnapshot
from .printer_inventory import get_saved_printer_inventory, validate_printer_inventory_dispatch
from .printer_inventory_contract import validate_printer_inventory_result


def printer_result(machine_id, *, rows=None, status='available', total=None, error=None):
    rows = rows if rows is not None else [{
        'name': 'FollowMe Queue', 'queue_type': 'remote_connection', 'server': 'print01.example.invalid',
        'share_name': 'FollowMe',
        'driver': {'name': 'Vendor Driver', 'version': None, 'architecture': 'Windows x64', 'information_status': 'available'},
        'port': {'name': 'WSD-123', 'protocol': 'WSD', 'address': None, 'information_status': 'available'},
        'queue_status': 'ready', 'context': 'machine', 'gpo_origin': 'unknown', 'default_status': 'unavailable',
    }]
    total = len(rows) if total is None else total
    if status == 'not_present':
        rows, total = [], 0
    return {'schema_version': 1, 'machine_id': machine_id, 'read_only': True,
        'collected_at': timezone.now().isoformat(), 'collection_status': status,
        'context': {'scope': 'machine', 'default_printer_status': 'unavailable', 'default_printer': None},
        'spooler': {'status': 'running', 'information_status': 'available'},
        'total_printers': total, 'printers': rows, 'error_code': error}


@override_settings(NIGHTOWL_PRINTER_INVENTORY_ENABLED=True)
class PrinterInventoryContractTests(TestCase):
    def setUp(self):
        self.machine, self.token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PRINTER', machine_id=str(uuid.uuid4()), agent_version='0.9.0-test',
            last_seen_at=timezone.now(), status=AgentMachine.STATUS_ONLINE)
        self.operator = get_user_model().objects.create_superuser('synthetic-printer-operator', password='fixture-only')
        self.client.force_login(self.operator)
        self.agent = Client(HTTP_AUTHORIZATION='Bearer ' + self.token)
        self.url = reverse('printer-inventory', args=[self.machine.pk])
        self.capability = 'collect_printer_inventory:1'
        self.heartbeat()

    def heartbeat(self, capabilities=None):
        return InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
            collected_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                'agent_version': self.machine.agent_version, 'agent': {'capabilities': capabilities if capabilities is not None
                    else [self.capability, 'jobs_protocol_v2']}})

    def test_default_flag_and_missing_capability_fail_closed(self):
        with override_settings(NIGHTOWL_PRINTER_INVENTORY_ENABLED=False):
            self.assertEqual(self.client.get(self.url).json()['reason_code'], 'collection_disabled')
            self.assertEqual(self.client.post(self.url, json.dumps({'request_id': str(uuid.uuid4())}),
                content_type='application/json').status_code, 409)
        self.heartbeat([])
        self.assertEqual(self.client.get(self.url).json()['reason_code'], 'capability_unconfirmed')
        self.heartbeat(['collect_printer_inventory:1'])
        self.assertEqual(self.client.get(self.url).json()['reason_code'], 'capability_unconfirmed')

    def test_post_rejects_missing_csrf_without_creating_job(self):
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.operator)
        response = csrf.post(self.url, json.dumps({'request_id': str(uuid.uuid4())}), content_type='application/json')
        self.assertEqual(response.status_code, 403)
        self.assertFalse(AgentJob.objects.filter(job_type=AgentJob.TYPE_COLLECT_PRINTERS).exists())

    def test_endpoint_page_renders_real_inventory_only_for_authorized_operator(self):
        InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
            collected_at=timezone.now(), raw_payload={'machine_id': self.machine.machine_id,
                'collections': {'printer_inventory': printer_result(self.machine.machine_id)}})
        page = self.client.get(reverse('endpoint-detail', args=[self.machine.pk]))
        self.assertContains(page, 'FollowMe Queue')
        self.assertContains(page, 'data-printer-refresh')
        self.assertContains(page, 'contexto de serviço da máquina')
        self.assertContains(page, 'Filas visíveis somente na sessão interativa do usuário não são consultadas')

    def test_inventory_age_uses_collector_timestamp_not_backend_receipt(self):
        collected_at = timezone.now() - timedelta(days=9)
        inventory = printer_result(self.machine.machine_id)
        inventory['collected_at'] = collected_at.isoformat()
        snapshot = InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
            collected_at=collected_at, raw_payload={'machine_id': self.machine.machine_id,
                'collections': {'printer_inventory': inventory}})
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['collected_at'], collected_at.isoformat())
        self.assertGreater(snapshot.received_at, collected_at)
        self.assertEqual(get_saved_printer_inventory(self.machine)[1], collected_at)
        self.assertContains(self.client.get(reverse('endpoint-detail', args=[self.machine.pk])),
            'Dados antigos (mais de 7 dias)')

    def test_saved_evidence_for_previous_machine_identity_is_not_presented(self):
        InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
            collected_at=timezone.now(), raw_payload={'machine_id': self.machine.machine_id,
                'collections': {'printer_inventory': printer_result(self.machine.machine_id)}})
        self.machine.machine_id = str(uuid.uuid4())
        self.machine.save(update_fields=['machine_id'])
        response = self.client.get(self.url)
        self.assertEqual(response.json()['inventory']['collection_status'], 'identity_mismatch')
        self.assertEqual(response.json()['inventory']['printers'], [])
        self.assertIsNone(response.json()['collected_at'])
        self.assertNotContains(self.client.get(reverse('endpoint-detail', args=[self.machine.pk])), 'FollowMe Queue')

    def test_identity_ambiguity_offline_and_missing_permission_block_request(self):
        duplicate, _ = AgentMachine.create_with_token(hostname='ANOTHER-HOST', machine_id=self.machine.machine_id,
            agent_version=self.machine.agent_version, last_seen_at=timezone.now())
        self.assertEqual(self.client.get(self.url).json()['reason_code'], 'identity_unavailable')
        duplicate.delete()
        self.machine.status = AgentMachine.STATUS_OFFLINE
        self.machine.save(update_fields=['status'])
        self.assertEqual(self.client.get(self.url).json()['reason_code'], 'endpoint_offline')
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['status'])
        ordinary = get_user_model().objects.create_user('synthetic-printer-reader')
        self.client.force_login(ordinary)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertFalse(AgentJob.objects.filter(job_type=AgentJob.TYPE_COLLECT_PRINTERS).exists())

    def test_versioned_payload_requires_exact_endpoint_identity_and_fields(self):
        payload = {'schema_version': 1, 'endpoint_machine_id': self.machine.machine_id}
        self.assertEqual(validate_internal_payload('collect_printers', payload), payload)
        with self.assertRaises(ValueError):
            validate_internal_payload('collect_printers', {**payload, 'command': 'Get-Printer'})
        with self.assertRaisesMessage(ValueError, 'identity_unavailable'):
            create_internal_job(self.operator, self.machine.pk, AgentJob.TYPE_COLLECT_PRINTERS,
                                {**payload, 'endpoint_machine_id': 'different-machine'})

    def test_completion_contract_distinguishes_absence_partial_unavailable_and_error(self):
        job = create_internal_job(self.operator, self.machine.pk, AgentJob.TYPE_COLLECT_PRINTERS,
            {'schema_version': 1, 'endpoint_machine_id': self.machine.machine_id})
        valid_statuses = [printer_result(self.machine.machine_id),
            printer_result(self.machine.machine_id, status='not_present'),
            printer_result(self.machine.machine_id, status='unavailable', error='PRINTER_QUERY_UNAVAILABLE'),
            printer_result(self.machine.machine_id, status='failed', error='PRINTER_QUERY_FAILED'),
            printer_result(self.machine.machine_id, rows=[], total=201, status='partial', error='PRINTER_LIMIT_REACHED')]
        for output in valid_statuses:
            with self.subTest(status=output['collection_status']):
                validate_printer_inventory_result(job, output)
        invalid = [
            {**valid_statuses[0], 'machine_id': 'other-machine'},
            {**valid_statuses[0], 'read_only': False},
            {**valid_statuses[0], 'spooler': {'status': 'running'}},
            {**valid_statuses[0], 'printers': [valid_statuses[0]['printers'][0]] * 2, 'total_printers': 2},
            {**valid_statuses[0], 'collection_status': 'not_present'},
            {**valid_statuses[0], 'collection_status': 'failed', 'error_code': 'arbitrary'},
        ]
        for output in invalid:
            with self.subTest(output=output), self.assertRaises(ValueError):
                validate_printer_inventory_result(job, output)

    def test_manual_read_only_job_pull_ack_and_snapshot_persistence(self):
        request_id = str(uuid.uuid4())
        submitted = self.client.post(self.url, json.dumps({'request_id': request_id}), content_type='application/json')
        self.assertEqual(submitted.status_code, 202)
        replay = self.client.post(self.url, json.dumps({'request_id': request_id}), content_type='application/json')
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(replay.json()['job_id'], submitted.json()['job_id'])
        job = AgentJob.objects.get(pk=submitted.json()['job_id'])
        self.assertEqual(job.job_type, 'collect_printers')
        self.assertEqual(job.payload, {'schema_version': 1, 'endpoint_machine_id': self.machine.machine_id})
        pull = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(pull.status_code, 200)
        self.assertEqual([item['type'] for item in pull.json()['jobs']], ['collect_printers'])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)
        result_id = str(uuid.uuid4())
        output = printer_result(self.machine.machine_id)
        ack = {'job_id': str(job.pk), 'status': 'completed', 'machine_id': self.machine.machine_id,
            'result': {'machine_id': self.machine.machine_id, 'agent_version': self.machine.agent_version,
                       'output_truncated': False, 'output': output}}
        accepted = self.agent.post(reverse('agent-jobs-result'), json.dumps(ack), content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id)
        self.assertEqual(accepted.status_code, 200)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertEqual(job.result['output']['printers'][0]['name'], 'FollowMe Queue')
        snapshot = self.machine.inventory_snapshots.order_by('-received_at').first()
        self.assertEqual(snapshot.raw_payload['collections']['printer_inventory']['printers'][0]['name'], 'FollowMe Queue')
        poll = self.client.get(reverse('printer-inventory-job', args=[self.machine.pk, job.pk]))
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.json()['inventory']['machine_id'], self.machine.machine_id)

    def _pull_cancelled_printer_job(self, mutate=None, *, disable_flag=False):
        job = create_internal_job(self.operator, self.machine.pk, AgentJob.TYPE_COLLECT_PRINTERS,
            {'schema_version': 1, 'endpoint_machine_id': self.machine.machine_id}, request_id=str(uuid.uuid4()))
        if mutate:
            mutate()
        with override_settings(NIGHTOWL_PRINTER_INVENTORY_ENABLED=not disable_flag):
            response = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        job.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['jobs'])
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(job.error_code, 'PRINTER_INVENTORY_AUTHORIZATION_REVOKED')
        self.assertTrue(AgentJob.objects.filter(pk=job.pk).exists())

    def test_pull_revalidates_flag_capability_and_protocol(self):
        self._pull_cancelled_printer_job(disable_flag=True)
        self._pull_cancelled_printer_job(lambda: self.heartbeat([]))
        self.heartbeat()
        job = create_internal_job(self.operator, self.machine.pk, AgentJob.TYPE_COLLECT_PRINTERS,
            {'schema_version': 1, 'endpoint_machine_id': self.machine.machine_id}, request_id=str(uuid.uuid4()))
        response = self.agent.get(reverse('agent-jobs-pull'))
        job.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['jobs'])
        self.assertEqual(job.status, AgentJob.STATUS_QUEUED)

    def test_pull_revalidates_requester_permissions_identity_and_lifecycle(self):
        def revoke_operator():
            self.operator.is_superuser = False
            self.operator.is_staff = False
            self.operator.save(update_fields=['is_superuser', 'is_staff'])
        self._pull_cancelled_printer_job(revoke_operator)
        self.operator.is_superuser = True
        self.operator.is_staff = True
        self.operator.save(update_fields=['is_superuser', 'is_staff'])
        self._pull_cancelled_printer_job(lambda: setattr(self.machine, 'machine_id', 'changed-id') or
            self.machine.save(update_fields=['machine_id']))
        self.machine.refresh_from_db()
        self.heartbeat()
        self._pull_cancelled_printer_job(lambda: AgentMachine.create_with_token(hostname='DUPLICATE',
            machine_id=self.machine.machine_id, agent_version=self.machine.agent_version,
            last_seen_at=timezone.now(), status=AgentMachine.STATUS_ONLINE))

    def test_pull_cancels_job_after_terminal_lifecycle_and_dispatch_helper_accepts_valid_job(self):
        job = create_internal_job(self.operator, self.machine.pk, AgentJob.TYPE_COLLECT_PRINTERS,
            {'schema_version': 1, 'endpoint_machine_id': self.machine.machine_id})
        validate_printer_inventory_dispatch(job, self.machine, protocol_v2=True)
        self.machine.agent_lifecycle_status = 'uninstalled'
        self.machine.save(update_fields=['agent_lifecycle_status'])
        job.status = AgentJob.STATUS_QUEUED
        job.save(update_fields=['status'])
        response = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        job.refresh_from_db()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()['jobs'])
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)


@override_settings(NIGHTOWL_PRINTER_INVENTORY_ENABLED=True)
class PrinterInventoryBrowserTests(LiveServerTestCase):
    @skipUnless(os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') == '1', 'Explicit isolated browser gate required')
    def test_endpoint_printer_inventory_responsive_real_ui(self):
        endpoint, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-PRINTER-UI',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=timezone.now(),
            status=AgentMachine.STATUS_ONLINE)
        inventory = printer_result(endpoint.machine_id)
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            raw_payload={'machine_id': endpoint.machine_id, 'agent_version': endpoint.agent_version,
                'collections': {'printer_inventory': inventory}})
        user = get_user_model().objects.create_superuser('synthetic-printer-ui', password='fixture-only')
        self.client.force_login(user)
        endpoint_url = reverse('endpoint-detail', args=[endpoint.pk])
        result = subprocess.run(['node', str(Path(settings.BASE_DIR) / 'tests/frontend/test_endpoint_printer_inventory_e2e.cjs')],
            env={**os.environ, 'NIGHTOWL_E2E_SERVER': self.live_server_url,
                 'NIGHTOWL_TEST_CHROME': os.environ.get('NIGHTOWL_TEST_CHROME', ''),
                 'NIGHTOWL_E2E_ENDPOINT': str(endpoint.pk),
                 'NIGHTOWL_E2E_ENDPOINT_URL': endpoint_url,
                 'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value},
            capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(AgentJob.objects.exists(), 'Browser fixture must not create a real remote job.')
        print(result.stdout.strip())
