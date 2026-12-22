import copy
from datetime import timedelta
from django.test import tag
import json
import os
import subprocess
import uuid
from dataclasses import FrozenInstanceError, replace
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import Client, LiveServerTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (AgentMachine, AgentJob, AgentJobResultReceipt, ApprovedScriptVersion,
                     AuditEvent, InventorySnapshot)
from .operational_actions import create_action_job, validate_payload
from .native_actions import materialized_action_timeout
from .script_library import CATALOG, DEMO, capability, resolve
from .tests_script_library_support import ensure_approved_script_record

E2E_SCRIPT = CATALOG[('connectivity_dns', 2)]


def payload():
    return {'action_id': 'run_approved_script', 'action_version': 1, 'parameters': {
        'script_id': DEMO.script_id, 'script_version': DEMO.version, 'sha256': DEMO.sha256, 'parameters': {}}}


def heartbeat(machine, script=DEMO):
    return InventorySnapshot.objects.create(machine=machine, hostname=machine.hostname, collected_at=timezone.now(),
        raw_payload={'snapshot_source': 'heartbeat', 'machine_id': machine.machine_id, 'agent_version': machine.agent_version,
            'agent': {'capabilities': ['jobs_protocol_v2', 'operational_action:run_approved_script:1', capability(script)]}})


@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_APPROVED_SCRIPTS_ENABLED=True)
class ScriptLibraryTests(TestCase):
    def setUp(self):
        self.machine, token = AgentMachine.create_with_token(hostname='SYNTHETIC-SCRIPT', machine_id=str(uuid.uuid4()))
        self.agent = Client(HTTP_AUTHORIZATION='Bearer ' + token)
        self.operator = get_user_model().objects.create_superuser('synthetic-scripts', password='synthetic-only')
        self.client.force_login(self.operator)
        self.url = reverse('operational-action-create', args=[self.machine.pk])
        self.snapshot = heartbeat(self.machine)

    def create(self, value=None):
        return self.client.post(self.url, value or payload(), content_type='application/json')

    def pull(self, v2=True):
        return self.agent.get(reverse('agent-jobs-pull'), **({'HTTP_X_NIGHTOWL_JOB_PROTOCOL': '2'} if v2 else {}))

    def test_pinned_registry_real_bytes_and_immutability(self):
        self.assertEqual(resolve(DEMO.script_id, 1), DEMO)
        job = AgentJob(endpoint=self.machine, job_type='operational_action', timeout_seconds=DEMO.timeout_seconds,
            payload=payload())
        self.assertEqual(materialized_action_timeout(job), DEMO.timeout_seconds)
        with self.assertRaises(FrozenInstanceError):
            DEMO.version = 2
        from .script_library import CATALOG
        with self.assertRaises(TypeError):
            CATALOG[(DEMO.script_id, 2)] = DEMO
        with patch('agents.script_library.Path.read_bytes', return_value=b'modified'):
            with self.assertRaisesMessage(ValueError, 'script_integrity_mismatch'):
                validate_payload(payload())
        with patch('agents.script_library.Path.read_bytes', side_effect=OSError):
            self.assertEqual(self.create().status_code, 400)
        ApprovedScriptVersion.objects.filter(script_id=DEMO.script_id, version=DEMO.version).update(status='pending')
        with self.assertRaisesMessage(ValueError, 'script_not_approved'):
            resolve(DEMO.script_id, DEMO.version)
        ApprovedScriptVersion.objects.filter(script_id=DEMO.script_id, version=DEMO.version).update(status='approved')
        self.assertFalse(AgentJob.objects.exists())

    def test_reject_unknown_version_hash_parameters_content_and_runtime(self):
        invalid = [('script_id', 'unknown'), ('script_version', 2), ('script_version', True),
            ('script_version', '1'), ('sha256', '0' * 64), ('parameters', {'command': 'whoami'}),
            ('content', 'whoami'), ('runtime', 'cmd.exe'), ('path', 'C:\\anything.ps1')]
        for field, value in invalid:
            body = payload()
            body['parameters'][field] = value
            self.assertEqual(self.create(body).status_code, 400, field)
        self.assertFalse(AgentJob.objects.exists())

    def test_permissions_csrf_catalog_and_manual_access_uses_central_permission(self):
        self.client.logout()
        self.assertEqual(self.create().status_code, 403)
        self.assertEqual(self.agent.get(reverse('approved-script-catalog')).status_code, 403)
        user = get_user_model().objects.create_user('script-reader', is_staff=True)
        self.client.force_login(user)
        self.assertEqual(self.create().status_code, 403)
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents',
            codename__in=['add_agentjob', 'view_agentmachine', 'view_approvedscriptversion',
                          'execute_approvedscriptversion', 'use_homologated_operations']))
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(user)
        self.assertEqual(csrf.post(self.url, payload(), content_type='application/json').status_code, 403)
        catalog = self.client.get(reverse('approved-script-catalog'))
        self.assertEqual(catalog.status_code, 200)
        self.assertEqual(catalog.json()['scripts'][0]['sha256'], DEMO.sha256)
        self.assertFalse(catalog.json()['scripts'][0]['parameter_schema']['additionalProperties'])
        with override_settings(NIGHTOWL_APPROVED_SCRIPTS_ENABLED=False):
            self.assertEqual(self.create().status_code, 201)

    def test_manual_script_start_ignores_automation_flag_but_respects_revocation_and_rbac(self):
        job = create_action_job(self.operator, self.machine.pk, payload())
        self.pull()
        with override_settings(NIGHTOWL_APPROVED_SCRIPTS_ENABLED=False):
            response = self.agent.post(reverse('agent-jobs-started', args=[job.pk]),
                {'machine_id': self.machine.machine_id}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        job.status = 'completed'
        job.save(update_fields=['status'])

        revoked_before_dispatch = create_action_job(self.operator, self.machine.pk, payload())
        with override_settings(NIGHTOWL_REVOKED_SCRIPT_VERSIONS=['environment_diagnostic:1']):
            self.assertEqual(self.pull().json()['jobs'], [])
        revoked_before_dispatch.refresh_from_db()
        self.assertEqual(revoked_before_dispatch.status, 'cancelled')

        revoked_job = create_action_job(self.operator, self.machine.pk, payload())
        self.pull()
        with override_settings(NIGHTOWL_REVOKED_SCRIPT_VERSIONS=['environment_diagnostic:1']):
            response = self.agent.post(reverse('agent-jobs-started', args=[revoked_job.pk]),
                {'machine_id': self.machine.machine_id}, content_type='application/json')
            self.assertEqual(response.status_code, 409)
        revoked_job.refresh_from_db()
        self.assertEqual(revoked_job.status, 'sent')
        self.assertIsNone(revoked_job.started_at)
        revoked_job.status = 'cancelled'
        revoked_job.save(update_fields=['status'])

        denied_job = create_action_job(self.operator, self.machine.pk, payload())
        self.pull()
        self.operator.is_active = False
        self.operator.save()
        self.assertEqual(self.agent.post(reverse('agent-jobs-started', args=[denied_job.pk]),
            {'machine_id': self.machine.machine_id}, content_type='application/json').status_code, 409)
        denied_job.refresh_from_db()
        self.assertIsNone(denied_job.started_at)

    def test_quarantine_duplicate_identity_capability_legacy_and_conflicts(self):
        for hostname in ('CS-CVEL-0029', 'CS-CVEL-0059', 'CS-CVEL-0133', 'CS-CVEL-0262'):
            self.machine.hostname = hostname
            self.machine.save()
            self.assertEqual(self.create().status_code, 400)
        self.machine.hostname = 'SYNTHETIC-SCRIPT'
        self.machine.save()
        other, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-DUPLICATE', machine_id=self.machine.machine_id)
        self.assertEqual(self.create().status_code, 400)
        other.delete()
        raw = copy.deepcopy(self.snapshot.raw_payload)
        raw['agent']['capabilities'] = ['operational_action:run_approved_script:1', 'unknown_capability']
        self.snapshot.raw_payload = raw
        self.snapshot.save()
        self.assertEqual(self.create().status_code, 400)
        self.snapshot.delete()
        heartbeat(self.machine)
        self.assertEqual(self.create().status_code, 201)
        self.assertEqual(self.create().status_code, 400)
        self.assertEqual(self.pull(v2=False).json()['jobs'], [])
        self.assertEqual(AgentJob.objects.get().status, 'cancelled')
        self.assertEqual(self.create().status_code, 201)
        self.assertEqual(len(self.pull().json()['jobs']), 1)

    def test_result_persistence_receipt_replay_and_revocation_after_execution(self):
        job = create_action_job(self.operator, self.machine.pk, payload())
        self.pull()
        self.assertEqual(self.agent.post(reverse('agent-jobs-started', args=[job.pk]),
            {'machine_id': self.machine.machine_id}, content_type='application/json').status_code, 200)
        output = {'schema_version': 1, 'action_id': 'run_approved_script', 'action_version': 1, 'success': True,
            'script_id': DEMO.script_id, 'script_version': 1, 'sha256': DEMO.sha256, 'runtime': DEMO.runtime,
            'diagnostic': {'utc': '2026-10-30T14:00:00.0000000Z', 'powershell_version': '5.1.19041.1'}}
        body = {'job_id': str(job.pk), 'machine_id': self.machine.machine_id, 'status': 'completed',
            'exit_code': 0, 'stdout': json.dumps(output['diagnostic']), 'stderr': '', 'duration_seconds': 1,
            'result': {'machine_id': self.machine.machine_id, 'output': output}}
        for key, value in [('sha256', '0' * 64), ('script_version', True), ('script_id', 'unknown'), ('runtime', 'cmd.exe')]:
            bad = copy.deepcopy(body)
            bad['result']['output'][key] = value
            self.assertEqual(self.agent.post(reverse('agent-jobs-result'), bad, content_type='application/json').status_code, 400)
        job.payload['action_version'] = True
        job.save()
        self.assertEqual(self.agent.post(reverse('agent-jobs-result'), body, content_type='application/json').status_code, 400)
        job.payload['action_version'] = 1
        job.save()
        with override_settings(NIGHTOWL_REVOKED_SCRIPT_VERSIONS=['environment_diagnostic:1']):
            for _ in range(2):
                response = self.agent.post(reverse('agent-jobs-result'), body, content_type='application/json',
                    HTTP_IDEMPOTENCY_KEY='synthetic-script-receipt')
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()['result_id'], 'synthetic-script-receipt')
        job.refresh_from_db()
        self.assertEqual(job.status, 'completed')
        self.assertEqual(job.result['output']['sha256'], DEMO.sha256)
        self.assertEqual(AgentJobResultReceipt.objects.filter(job=job).count(), 1)
        audit = AuditEvent.objects.get(event_type='job.created')
        self.assertEqual(audit.metadata['parameters']['sha256'], DEMO.sha256)

    def test_closed_catalog_schemas_and_approval_revocation_audit(self):
        from .script_library import CATALOG, validate_parameters
        dns = CATALOG[('connectivity_dns', 1)]
        self.assertEqual(validate_parameters(dns, {'hostname': 'updates.example.internal'}),
                         {'hostname': 'updates.example.internal'})
        for invalid in ({'hostname': 'bad host'}, {'hostname': 'x' * 254},
                        {'hostname': 'host.example', 'command': 'whoami'}, {}):
            with self.assertRaises(ValueError):
                validate_parameters(dns, invalid)
        record = ApprovedScriptVersion.objects.get(script_id=DEMO.script_id, version=DEMO.version)
        self.assertEqual(record.status, ApprovedScriptVersion.STATUS_APPROVED)
        self.assertTrue(record.automation_approved)
        self.assertEqual(self.client.post(reverse('approved-script-catalog'), {
            'action': 'revoke', 'script_id': DEMO.script_id, 'version': 1, 'reason': 'revisão de segurança solicitada'
        }, content_type='application/json').status_code, 403 if not self.operator.has_perm('agents.revoke_approvedscriptversion') else 200)

    def test_diagnostic_v2_distinguishes_confirmed_absence_from_collection_failure(self):
        from .script_library import CATALOG, _validate_result
        dns = CATALOG[('connectivity_dns', 2)]
        _validate_result(dns, {'hostname': 'no-record.example', 'query_status': 'complete',
            'resolution': 'no_ip_records', 'addresses': []})
        _validate_result(dns, {'hostname': 'no-record.example', 'query_status': 'failed',
            'resolution': 'indeterminate', 'addresses': []})
        with self.assertRaisesMessage(ValueError, 'invalid_script_result'):
            _validate_result(dns, {'hostname': 'no-record.example', 'query_status': 'failed',
                'resolution': 'no_ip_records', 'addresses': []})

        domain = CATALOG[('domain_secure_channel', 2)]
        _validate_result(domain, {'computer_name': 'TEST', 'query_status': 'complete',
            'domain_membership': 'not_joined', 'domain': None, 'secure_channel': 'not_applicable'})
        _validate_result(domain, {'computer_name': 'TEST', 'query_status': 'failed',
            'domain_membership': 'indeterminate', 'domain': None, 'secure_channel': 'indeterminate'})
        with self.assertRaisesMessage(ValueError, 'invalid_script_result'):
            _validate_result(domain, {'computer_name': 'TEST', 'query_status': 'failed',
                'domain_membership': 'not_joined', 'domain': None, 'secure_channel': 'not_applicable'})

        printer = CATALOG[('printer_spooler', 2)]
        failed_queue = {'collection_status': 'partial', 'service_query_status': 'complete',
            'spooler_state': 'Running', 'startup_query_status': 'complete', 'startup_type': 'Automatic',
            'queue_query_status': 'failed', 'queue_count': None}
        _validate_result(printer, failed_queue)
        with self.assertRaisesMessage(ValueError, 'invalid_script_result'):
            _validate_result(printer, {**failed_queue, 'queue_count': 0})
        _validate_result(printer, {'collection_status': 'complete', 'service_query_status': 'complete',
            'spooler_state': 'Stopped', 'startup_query_status': 'complete', 'startup_type': 'Disabled',
            'queue_query_status': 'complete', 'queue_count': 0})

        storage = CATALOG[('storage_diagnostic', 2)]
        _validate_result(storage, {'query_status': 'complete', 'volumes': []})
        _validate_result(storage, {'query_status': 'failed', 'volumes': None})
        with self.assertRaisesMessage(ValueError, 'invalid_script_result'):
            _validate_result(storage, {'query_status': 'failed', 'volumes': []})

    def test_v2_registry_migration_seed_and_embedded_source_are_consistent(self):
        import hashlib
        from .script_library import CATALOG
        for script_id in ('connectivity_dns', 'domain_secure_channel', 'printer_spooler', 'storage_diagnostic'):
            script = CATALOG[(script_id, 2)]
            self.assertEqual(hashlib.sha256((Path(settings.BASE_DIR) / 'agents/approved_scripts' /
                script.content_file).read_bytes()).hexdigest(), script.sha256)
            row = ApprovedScriptVersion.objects.get(script_id=script_id, version=2)
            self.assertEqual(row.sha256, script.sha256)
            self.assertEqual(row.result_schema, script.result_schema)
            self.assertEqual(ApprovedScriptVersion.objects.get(script_id=script_id, version=1).status,
                             ApprovedScriptVersion.STATUS_REVOKED)

    @override_settings(NIGHTOWL_REVOKED_SCRIPT_VERSIONS=['connectivity_dns:2'])
    def test_catalog_reflects_configuration_revocation(self):
        from .script_library import CATALOG
        response = self.client.get(reverse('approved-script-catalog'))
        self.assertEqual(response.status_code, 200)
        item = next(value for value in response.json()['scripts']
                    if value['script_id'] == 'connectivity_dns' and value['version'] == 2)
        self.assertEqual(item['status'], ApprovedScriptVersion.STATUS_REVOKED)
        self.assertTrue(item['revoked'])
        self.assertFalse(item['approved'])
        with self.assertRaisesMessage(ValueError, 'script_revoked'):
            resolve('connectivity_dns', 2)

    def test_batch_execution_is_atomic_and_idempotent(self):
        second, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-SCRIPT-SECOND', machine_id=str(uuid.uuid4()))
        heartbeat(second)
        url = reverse('approved-script-batch-execute')
        key = 'approved-script-batch-2026-0001'
        body = {'endpoint_ids': [str(self.machine.pk), str(second.pk)], 'script': payload()['parameters']}
        first = self.client.post(url, body, content_type='application/json', HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(first.status_code, 201)
        replay = self.client.post(url, body, content_type='application/json', HTTP_IDEMPOTENCY_KEY=key)
        self.assertEqual(replay.status_code, 201)
        self.assertEqual(first.json(), replay.json())
        self.assertEqual(AgentJob.objects.filter(job_type='operational_action').count(), 2)
        self.assertEqual(self.client.post(url, {'endpoint_ids': [str(self.machine.pk), str(self.machine.pk)],
            'script': payload()['parameters']}, content_type='application/json', HTTP_IDEMPOTENCY_KEY=key).status_code, 400)

    def test_batch_validation_failure_rolls_back_jobs_already_materialized(self):
        second, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-SCRIPT-SECOND', machine_id=str(uuid.uuid4()))
        heartbeat(second)
        ordered = sorted((self.machine, second), key=lambda endpoint: str(endpoint.pk))
        invalid_endpoint = ordered[-1]
        InventorySnapshot.objects.create(machine=invalid_endpoint, hostname=invalid_endpoint.hostname,
            collected_at=timezone.now(), received_at=timezone.now() + timedelta(seconds=1),
            raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': invalid_endpoint.machine_id, 'agent_version': invalid_endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2']}})
        response = self.client.post(reverse('approved-script-batch-execute'), {
            'endpoint_ids': [str(endpoint.pk) for endpoint in ordered], 'script': payload()['parameters']
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='approved-script-atomic-0001')
        self.assertEqual(response.status_code, 409)
        self.assertFalse(AgentJob.objects.filter(job_type='operational_action').exists())


@override_settings(NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True, NIGHTOWL_APPROVED_SCRIPTS_ENABLED=True)
class ScriptLibraryE2ETests(LiveServerTestCase):
    def setUp(self):
        super().setUp()
        ensure_approved_script_record(E2E_SCRIPT)

    @tag('windows_e2e')
    def test_actual_powershell_diagnostic_v2_persisted_with_exact_ack(self):
        dll = Path(settings.BASE_DIR) / 'NightOwl.Agent.Windows.Tests/bin/Release/net8.0-windows/NightOwl.Agent.Windows.Tests.dll'
        self.assertTrue(dll.exists(), 'Build affected .NET projects first.')
        machine, token = AgentMachine.create_with_token(hostname='SYNTHETIC-SCRIPT-E2E', machine_id=str(uuid.uuid4()))
        operator = get_user_model().objects.create_superuser('synthetic-script-e2e', password='synthetic-only')
        heartbeat(machine, E2E_SCRIPT)
        job_payload = {'action_id': 'run_approved_script', 'action_version': 1, 'parameters': {
            'script_id': E2E_SCRIPT.script_id, 'script_version': E2E_SCRIPT.version,
            'sha256': E2E_SCRIPT.sha256, 'parameters': {'hostname': 'localhost'}}}
        job = create_action_job(operator, machine.pk, job_payload)
        result = subprocess.run(['dotnet', str(dll), '--approved-scripts-e2e'], capture_output=True, text=True, timeout=100,
            env={**os.environ, 'NIGHTOWL_TEST_SERVER': self.live_server_url, 'NIGHTOWL_TEST_TOKEN': token,
                'NIGHTOWL_TEST_MACHINE': machine.machine_id, 'NIGHTOWL_TEST_JOB_COUNT': '1'})
        self.assertEqual(result.returncode, 0, 'Local script E2E failed; raw output withheld.')
        evidence = json.loads(next(line.split('=', 1)[1] for line in result.stdout.splitlines() if line.startswith('JOB_PROTOCOL_TIMINGS=')))
        self.assertIn('result_ack', evidence['jobs'][str(job.pk)])
        job.refresh_from_db()
        if job.status != 'completed':
            print('SCRIPT_E2E_FAILURE=' + json.dumps({'stage': 'result', 'status': job.status,
                'agent_exit_code': result.returncode,
                'error_code': (job.result or {}).get('error_code'),
                'error_message': (job.result or {}).get('error_message')}))
        self.assertEqual(job.status, 'completed')
        self.assertEqual(job.result['output']['sha256'], E2E_SCRIPT.sha256)
        self.assertEqual(job.result['output']['diagnostic']['query_status'], 'complete')
        self.assertIn(job.result['output']['diagnostic']['resolution'], ('resolved', 'no_ip_records'))
        self.assertEqual(AgentJobResultReceipt.objects.filter(job=job).count(), 1)
