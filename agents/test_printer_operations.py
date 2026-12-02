import json
import os
import subprocess
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.conf import settings
from django.test import Client, LiveServerTestCase, TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from .models import AgentJob, AgentMachine, AuditEvent, InventorySnapshot
from .printer_operations import (create_printer_operation_job, unreconciled_printer_operation,
                                 validate_printer_completion)
from .printer_profiles import approve_printer_profile_revision, create_printer_profile_revision


def _unc_profile(actor):
    profile, revision = create_printer_profile_revision(actor, friendly_name='Finance queue',
        description='Synthetic approved queue', reason='Test fixture only', configuration={
            'schema_version': 2,
            'connection': {'type': 'shared_unc', 'scope': 'machine',
                           'path': r'\\print01.example.test\Finance'},
            'driver': {'strategy': 'server_managed', 'name': '', 'architecture': ''},
        })
    approve_printer_profile_revision(actor, profile.pk, revision.revision, 'Test approval only')
    return profile, revision


@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
                   NIGHTOWL_PRINTER_OPERATIONS_ENABLED=True)
class PrinterOperationContractTests(TestCase):
    def setUp(self):
        self.machine, token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PRINTER-08C', machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE)
        self.operator = get_user_model().objects.create_superuser('synthetic-printer-operator')
        self.client.force_login(self.operator)
        self.agent = Client(HTTP_AUTHORIZATION='Bearer ' + token)
        self.request_id = str(uuid.uuid4())
        self.profile, self.revision = _unc_profile(self.operator)
        self.snapshot = InventorySnapshot.objects.create(machine=self.machine, hostname=self.machine.hostname,
            collected_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                'agent_version': self.machine.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'operational_action:printer_profile_operation:1']}})
        self.url = reverse('printer-operation-create', args=[self.machine.pk])

    def request_body(self, operation='install', request_id=None):
        return {'profile_id': str(self.profile.pk), 'revision': self.revision.revision,
                'operation': operation, 'request_id': request_id or self.request_id,
                'confirmed_endpoint_id': str(self.machine.pk)}

    def output(self, job, *, state='pending_logon'):
        params = job.payload['parameters']
        snapshot = json.loads(params['profile_snapshot_json'])
        return {'schema_version': 1, 'action_id': 'printer_profile_operation', 'action_version': 1,
            'success': True, 'machine_id': self.machine.machine_id,
            'profile_id': snapshot['profile_id'], 'revision': snapshot['revision'],
            'configuration_sha256': snapshot['configuration_sha256'],
            'operation': params['operation'], 'state': state, 'queue_name': r'\\print01.example.test\Finance',
            'connection_state': ('present' if state == 'verified' else 'unknown' if state == 'pending_logon' else 'absent'),
            'changed': params['operation'] != 'verify', 'requires_logon': state == 'pending_logon', 'error_code': ''}

    def test_feature_default_and_allowlist_fail_closed(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ENABLED=False):
            self.assertEqual(self.client.get(self.url).json()['reason_code'], 'printer_operations_disabled')
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=()):
            self.assertEqual(self.client.get(self.url).json()['reason_code'], 'printer_endpoint_not_allowed')
            self.assertEqual(self.client.post(self.url, data=json.dumps(self.request_body()),
                content_type='application/json').status_code, 409)

    def test_api_creates_frozen_idempotent_job_and_audits_operator(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            response = self.client.post(self.url, data=json.dumps(self.request_body()), content_type='application/json')
            self.assertEqual(response.status_code, 202, response.content)
            duplicate = self.client.post(self.url, data=json.dumps(self.request_body()), content_type='application/json')
        self.assertEqual(duplicate.status_code, 202)
        self.assertEqual(duplicate.json()['job_id'], response.json()['job_id'])
        job = AgentJob.objects.get(pk=response.json()['job_id'])
        self.assertEqual(job.payload['action_id'], 'printer_profile_operation')
        self.assertEqual(job.payload['parameters']['endpoint_machine_id'], self.machine.machine_id)
        self.assertEqual(job.payload['parameters']['operator_snapshot'], self.operator.username)
        self.assertEqual(job.timeout_seconds, 120)
        self.assertTrue(AuditEvent.objects.filter(event_type='printer.operation.requested', endpoint=self.machine).exists())

    def test_pull_revalidates_profile_and_revocation_cancels_before_dispatch(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            job = create_printer_operation_job(self.operator, self.machine.pk, self.profile.pk, 1,
                'install', self.request_id, str(self.machine.pk))
            from .printer_profiles import revoke_printer_profile_revision
            revoke_printer_profile_revision(self.operator, self.profile.pk, 1, 'Synthetic revocation')
            response = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(response.json()['jobs'], [])
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertFalse(job.dispatched_at)

    def test_dispatch_ack_replay_and_late_ack_reconciliation(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            created = self.client.post(self.url, data=json.dumps(self.request_body()), content_type='application/json')
            self.assertEqual(created.status_code, 202, created.content)
            job_id = created.json()['job_id']
            pulled = self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
            self.assertEqual(pulled.status_code, 200)
            self.assertEqual(pulled.json()['jobs'][0]['id'], job_id)
            job = AgentJob.objects.get(pk=job_id)
            self.assertEqual(job.status, AgentJob.STATUS_SENT)
            result = {'job_id': str(job.pk), 'machine_id': self.machine.machine_id, 'status': 'completed',
                      'result': {'machine_id': self.machine.machine_id, 'output': self.output(job)}}
            for _ in range(2):
                ack = self.agent.post(reverse('agent-jobs-result'), data=json.dumps(result), content_type='application/json',
                                      HTTP_IDEMPOTENCY_KEY='printer-08c-result-1')
                self.assertEqual(ack.status_code, 200, ack.content)
            job.refresh_from_db()
            self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
            self.assertEqual(AgentJob.objects.filter(endpoint=self.machine, payload__action_id='printer_profile_operation').count(), 1)

    def test_timed_out_dispatched_job_accepts_verified_late_ack_and_blocks_ambiguous_retry(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            job = create_printer_operation_job(self.operator, self.machine.pk, self.profile.pk, 1,
                'install', self.request_id, str(self.machine.pk))
            AgentJob.objects.filter(pk=job.pk).update(status=AgentJob.STATUS_TIMED_OUT,
                dispatched_at=timezone.now() - timedelta(minutes=1), finished_at=timezone.now())
            result = {'job_id': str(job.pk), 'machine_id': self.machine.machine_id, 'status': 'completed',
                      'result': {'machine_id': self.machine.machine_id, 'output': self.output(job)}}
            ack = self.agent.post(reverse('agent-jobs-result'), data=json.dumps(result), content_type='application/json',
                                  HTTP_IDEMPOTENCY_KEY='printer-08c-late-result')
            self.assertEqual(ack.status_code, 200, ack.content)
            job.refresh_from_db()
            self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
            self.assertIsNone(unreconciled_printer_operation(self.machine))

    def test_conflicting_identity_or_profile_hash_ack_is_rejected(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            job = create_printer_operation_job(self.operator, self.machine.pk, self.profile.pk, 1,
                'verify', self.request_id, str(self.machine.pk))
            self.agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
            output = self.output(job)
            output['configuration_sha256'] = '0' * 64
            result = {'job_id': str(job.pk), 'machine_id': self.machine.machine_id, 'status': 'completed',
                      'result': {'machine_id': self.machine.machine_id, 'output': output}}
            response = self.agent.post(reverse('agent-jobs-result'), data=json.dumps(result), content_type='application/json')
        self.assertEqual(response.status_code, 400)

    def test_completion_state_is_bound_to_the_requested_operation_and_profile(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            for operation, valid_state, invalid_state in (
                    ('install', 'verified', 'removed'), ('update', 'pending_logon', 'not_present'),
                    ('repair', 'verified', 'removed'), ('remove', 'removed', 'verified'),
                    ('verify', 'not_present', 'removed')):
                request_id = str(uuid.uuid4())
                job = create_printer_operation_job(self.operator, self.machine.pk, self.profile.pk, 1,
                    operation, request_id, str(self.machine.pk))
                result = {'machine_id': self.machine.machine_id, 'output': self.output(job, state=valid_state)}
                self.assertTrue(validate_printer_completion(job, result))
                invalid = self.output(job, state=invalid_state)
                invalid['connection_state'] = 'absent' if invalid_state in {'removed', 'not_present'} else 'present'
                invalid['requires_logon'] = invalid_state == 'pending_logon'
                with self.assertRaises(ValueError):
                    validate_printer_completion(job, {'machine_id': self.machine.machine_id, 'output': invalid})
                AgentJob.objects.filter(pk=job.pk).update(status=AgentJob.STATUS_FAILED)

    def test_expired_capability_and_duplicate_machine_identity_fail_closed(self):
        from .printer_operations import _endpoint_allowed
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            InventorySnapshot.objects.filter(pk=self.snapshot.pk).update(
                received_at=timezone.now() - timedelta(minutes=16))
            self.assertEqual(_endpoint_allowed(self.machine),
                (False, 'printer_operation_capability_unconfirmed'))
            self.snapshot.refresh_from_db()
            raw = self.snapshot.raw_payload
            raw['agent']['capabilities'] = ['jobs_protocol_v2']
            self.snapshot.raw_payload = raw
            self.snapshot.received_at = timezone.now()
            self.snapshot.save()
            self.assertEqual(_endpoint_allowed(self.machine),
                (False, 'printer_operation_capability_unconfirmed'))
            duplicate, _ = AgentMachine.create_with_token(hostname='DUPLICATE-PRINTER-ID',
                machine_id=self.machine.machine_id, status=AgentMachine.STATUS_ONLINE)
            self.assertEqual(_endpoint_allowed(self.machine), (False, 'printer_identity_ambiguous'))

    def test_csrf_and_operator_permissions_are_required(self):
        from django.contrib.auth.models import Permission
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.operator)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            response = csrf_client.post(self.url, data=json.dumps(self.request_body()),
                content_type='application/json')
            self.assertEqual(response.status_code, 403)
            ordinary = get_user_model().objects.create_user('printer-read-only', is_staff=True)
            ordinary.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
                codename__in=['add_agentjob', 'view_agentmachine', 'view_agentjob', 'view_printerprofile']))
            self.client.force_login(ordinary)
            denied = self.client.post(self.url, data=json.dumps(self.request_body()),
                content_type='application/json')
            self.assertEqual(denied.status_code, 403)

    def test_endpoint_operator_can_use_approved_profile_without_editing_catalog_permission(self):
        from django.contrib.auth.models import Permission
        operator = get_user_model().objects.create_user('printer-endpoint-operator', is_staff=True)
        operator.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents', codename__in=[
            'add_agentjob', 'change_agentmachine', 'view_agentmachine', 'view_agentjob', 'view_printerprofile']))
        self.assertFalse(operator.has_perm('agents.change_printerprofile'))
        self.client.force_login(operator)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(self.machine.pk),)):
            self.assertTrue(self.client.get(self.url).json()['available'])
            response = self.client.post(self.url, data=json.dumps(self.request_body()),
                content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)


@skipUnlessDBFeature('has_select_for_update')
@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_PRINTER_OPERATIONS_ENABLED=True)
class PrinterOperationPostgreSQLConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_concurrent_replay_materializes_one_job_and_one_audit(self):
        machine, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-PRINTER-CONCURRENCY',
            machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE, agent_version='synthetic-v2')
        actor = get_user_model().objects.create_superuser('synthetic-printer-concurrency')
        profile, revision = _unc_profile(actor)
        InventorySnapshot.objects.create(machine=machine, hostname=machine.hostname,
            collected_at=timezone.now(), raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': machine.machine_id, 'agent_version': machine.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2',
                    'operational_action:printer_profile_operation:1']}})
        request_id = str(uuid.uuid4())
        override = override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(machine.pk),))
        with override:
            def create():
                close_old_connections()
                try:
                    user = get_user_model().objects.get(pk=actor.pk)
                    job = create_printer_operation_job(user, machine.pk, profile.pk, revision.revision,
                        'install', request_id, str(machine.pk))
                    return str(job.pk)
                finally:
                    close_old_connections()
            with ThreadPoolExecutor(max_workers=2) as pool:
                ids = list(pool.map(lambda _: create(), range(2)))
        self.assertEqual(ids[0], ids[1])
        self.assertEqual(AgentJob.objects.filter(endpoint=machine,
            payload__action_id='printer_profile_operation').count(), 1)
        self.assertEqual(AuditEvent.objects.filter(event_type='printer.operation.requested', endpoint=machine).count(), 1)


class PrinterOperationBrowserTests(LiveServerTestCase):
    @skipUnless(os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') == '1', 'Explicit isolated browser gate required')
    def test_endpoint_printer_operation_confirmation_and_mobile_layout(self):
        endpoint, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-PRINTER-OPS-UI',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-printer-v2', last_seen_at=timezone.now(),
            status=AgentMachine.STATUS_ONLINE)
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
            collected_at=timezone.now(), os_name='Windows 11',
            raw_payload={'machine_id': endpoint.machine_id, 'agent_version': endpoint.agent_version,
                'collections': {}})
        user = get_user_model().objects.create_superuser('synthetic-printer-ops-ui', password='fixture-only')
        self.client.force_login(user)
        with override_settings(NIGHTOWL_TEST_PREVIEW_MODE=False):
            endpoint_url = reverse('endpoint-detail', args=[endpoint.pk])
            result = subprocess.run(['node', str(Path(settings.BASE_DIR) /
                'tests/frontend/test_endpoint_printer_operations_e2e.cjs')], env={**os.environ,
                'NIGHTOWL_E2E_SERVER': self.live_server_url,
                'NIGHTOWL_TEST_CHROME': os.environ.get('NIGHTOWL_TEST_CHROME', ''),
                'NIGHTOWL_E2E_ENDPOINT': str(endpoint.pk), 'NIGHTOWL_E2E_MACHINE_ID': endpoint.machine_id,
                'NIGHTOWL_E2E_ENDPOINT_URL': endpoint_url,
                'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value},
                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(AgentJob.objects.exists(), 'Browser fixture must never create or dispatch a real printer job.')
        print(result.stdout.strip())
