import json
import uuid
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import AgentJob, AgentMachine, SoftwarePackageOperation, SoftwarePackageRecord
from .internal_jobs import validate_internal_payload
from .software_execution_profiles import execution_profile_digest
from .software_operation_contract import create_software_operation_job


class SoftwareOperationAgentProfileTests(TestCase):
    def setUp(self):
        self.machine, token = AgentMachine.create_with_token(hostname='SYNTHETIC-SOFTWARE', machine_id=str(uuid.uuid4()))
        self.agent = self.client_class(HTTP_AUTHORIZATION='Bearer ' + token)
        self.other, other_token = AgentMachine.create_with_token(hostname='SYNTHETIC-OTHER', machine_id=str(uuid.uuid4()))
        self.other_agent = self.client_class(HTTP_AUTHORIZATION='Bearer ' + other_token)
        self.product = str(uuid.uuid4()).upper()
        self.package = SoftwarePackageRecord.objects.create(
            friendly_name='Synthetic MSI', package_type=SoftwarePackageRecord.TYPE_MSI,
            approval_status=SoftwarePackageRecord.STATUS_APPROVED, artifact_key='synthetic/key',
            sha256='a' * 64, size_bytes=42,
        )
        self.profile = {
            'schema_version': 1,
            'install': {'method': 'msi', 'arguments': [], 'product_code': self.product},
            'update': {'method': 'msi_upgrade', 'arguments': []},
            'uninstall': {'method': 'msi_product_code', 'product_code': self.product},
            'detection': {'method': 'msi_product_code', 'product_code': self.product},
            'expected_version': '2.3.4', 'reboot_behavior': 'report_only',
        }
        self.job_payload = {
            'schema_version': 2, 'operation_id': str(uuid.uuid4()), 'operation': 'install',
            'request_id': str(uuid.uuid4()), 'package_uuid': str(self.package.pk),
            'artifact_sha256': 'a' * 64, 'artifact_revision': 1, 'profile_revision': 1,
            'profile_sha256': 'b' * 64,
        }
        self.job = AgentJob.objects.create(endpoint=self.machine, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
                                           payload=self.job_payload, status=AgentJob.STATUS_SENT)
        self.operation = SoftwarePackageOperation.objects.create(
            id=self.job_payload['operation_id'], request_id=self.job_payload['request_id'], job=self.job, endpoint=self.machine,
            endpoint_uuid_snapshot=self.machine.pk, machine_id_snapshot=self.machine.machine_id,
            package=self.package, operation='install', artifact_sha256='a' * 64, artifact_revision=1,
            profile_revision=1, profile_sha256='b' * 64, authorization='agents.execute_softwarepackageoperation',
            snapshot={'package': {'package_type': 'msi', 'profile': self.profile, 'size_bytes': 42}},
        )

    def test_profile_is_authenticated_exact_job_scoped_and_redacted(self):
        url = reverse('agent-software-operation-profile', args=[self.job.pk])
        with patch('agents.software_operation_contract.validate_software_operation_dispatch', return_value=self.operation) as revalidate:
            response = self.agent.get(url)
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['operation_id'], str(self.operation.pk))
        self.assertEqual(body['machine_id'], self.machine.machine_id)
        self.assertEqual(body['size_bytes'], 42)
        self.assertEqual(body['product_code'], self.product)
        self.assertEqual(body['expected_version'], '2.3.4')
        self.assertEqual(body['profile'], self.profile)
        self.assertNotIn('artifact_key', body)
        self.assertNotIn('operator', body)
        self.assertNotIn('url', body)
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        revalidate.assert_called_once_with(self.job, endpoint=self.machine, allow_dispatched=True)

    def test_profile_rejects_other_endpoint_queued_job_and_query_parameters(self):
        url = reverse('agent-software-operation-profile', args=[self.job.pk])
        with patch('agents.software_operation_contract.validate_software_operation_dispatch', return_value=self.operation):
            self.assertEqual(self.other_agent.get(url).status_code, 404)
            self.assertEqual(self.agent.get(url + '?token=synthetic').status_code, 400)
            self.job.status = AgentJob.STATUS_QUEUED
            self.job.save(update_fields=['status'])
            self.assertEqual(self.agent.get(url).status_code, 404)

    def test_v2_internal_payload_is_strict_and_legacy_v1_stays_unchanged(self):
        self.assertEqual(validate_internal_payload('install_software', self.job_payload), self.job_payload)
        with self.assertRaises(ValueError):
            validate_internal_payload('install_software', {**self.job_payload, 'package_id': 'extra'})
        with self.assertRaises(ValueError):
            validate_internal_payload('install_software', {'package_id': 'not-approved'})


class SoftwareOperationPullTimeoutTests(TestCase):
    """The pull envelope must carry the materialized operation timeout outside immutable v2 payload."""

    def setUp(self):
        self.operator = get_user_model().objects.create_superuser('software-pull-admin')
        self.package = SoftwarePackageRecord.objects.create(
            friendly_name='Synthetic EXE timeout', package_type=SoftwarePackageRecord.TYPE_EXE,
            approval_status=SoftwarePackageRecord.STATUS_APPROVED,
            approved_at=timezone.now(), approved_by=self.operator,
            artifact_key='synthetic/exe-timeout', sha256='d' * 64, size_bytes=42,
        )

    def test_materialization_and_effective_v2_pull_preserve_each_exe_timeout(self):
        from .software_execution_profiles import normalize_execution_profile

        for timeout in (60, 300, 900, 1800):
            with self.subTest(timeout=timeout):
                profile = normalize_execution_profile({
                    'schema_version': 2,
                    'install': {
                        'method': 'exe', 'arguments': ['/quiet'], 'timeout_seconds': timeout,
                        'accepted_exit_codes': [0], 'reboot_exit_codes': [],
                    },
                    'update': None,
                    'uninstall': None,
                    'detection': {
                        'method': 'registry_value', 'hive': 'HKLM', 'view': 'registry64',
                        'key': r'SOFTWARE\Vendor\TimeoutTest', 'value_name': 'DisplayVersion',
                    },
                    'expected_version': '2.0.0', 'reboot_behavior': 'report_only',
                }, 'exe')
                self.package.execution_profile = profile
                self.package.execution_profile_revision += 1
                self.package.execution_profile_sha256 = execution_profile_digest(profile)
                self.package.execution_profile_artifact_sha256 = self.package.sha256
                self.package.execution_profile_artifact_revision = self.package.artifact_revision
                self.package.execution_profile_status = 'approved'
                self.package.execution_profile_approved_at = timezone.now()
                self.package.execution_profile_approved_by = self.operator
                self.package.save(update_fields=[
                    'execution_profile', 'execution_profile_revision', 'execution_profile_sha256',
                    'execution_profile_artifact_sha256', 'execution_profile_artifact_revision',
                    'execution_profile_status', 'execution_profile_approved_at', 'execution_profile_approved_by',
                ])
                machine, token = AgentMachine.create_with_token(
                    hostname=f'SYNTHETIC-SOFTWARE-TIMEOUT-{timeout}', machine_id=str(uuid.uuid4()),
                )
                machine.status = AgentMachine.STATUS_ONLINE
                machine.last_seen_at = timezone.now()
                machine.save(update_fields=['status', 'last_seen_at'])
                request_id = str(uuid.uuid4())
                with patch('agents.software_operation_contract.internal_capability', return_value=True), \
                        patch('agents.software_operation_contract._artifact_matches', return_value=True):
                    operation, created = create_software_operation_job(
                        self.operator, machine.pk, self.package.pk, 'install', request_id,
                    )
                self.assertTrue(created)
                job = operation.job
                self.assertEqual(job.timeout_seconds, timeout)
                self.assertNotIn('timeout_seconds', job.payload)
                self.assertEqual(job.payload['schema_version'], 2)

                with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True), \
                        patch('agents.software_operation_contract.internal_capability', return_value=True), \
                        patch('agents.internal_jobs.internal_capability', return_value=True), \
                        patch('agents.software_operation_contract._artifact_matches', return_value=True):
                    response = self.client_class(HTTP_AUTHORIZATION='Bearer ' + token).get(
                        reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2',
                    )
                self.assertEqual(response.status_code, 200, response.content)
                pulled = next(item for item in response.json()['jobs'] if item['id'] == str(job.pk))
                self.assertEqual(pulled['timeout_seconds'], timeout)
                self.assertEqual(pulled['payload'], job.payload)
                self.assertNotIn('timeout_seconds', pulled['payload'])
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_SENT)

    def test_pull_preserves_msi_v2_and_legacy_v1_timeout_defaults(self):
        machine, token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-SOFTWARE-TIMEOUT-COMPAT', machine_id=str(uuid.uuid4()),
        )
        machine.status = AgentMachine.STATUS_ONLINE
        machine.last_seen_at = timezone.now()
        machine.save(update_fields=['status', 'last_seen_at'])
        msi_job = AgentJob.objects.create(
            endpoint=machine, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            payload={'schema_version': 2, 'operation_id': str(uuid.uuid4()), 'operation': 'install',
                     'request_id': str(uuid.uuid4()), 'package_uuid': str(self.package.pk),
                     'artifact_sha256': 'd' * 64, 'artifact_revision': 1,
                     'profile_revision': 1, 'profile_sha256': 'e' * 64},
        )
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True), \
                patch('agents.software_operation_contract.validate_software_operation_dispatch'), \
                patch('agents.internal_jobs.internal_capability', return_value=True):
            response = self.client_class(HTTP_AUTHORIZATION='Bearer ' + token).get(
                reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2',
            )
        self.assertEqual(response.status_code, 200, response.content)
        pulled_msi = {item['id']: item for item in response.json()['jobs']}
        self.assertEqual(pulled_msi[str(msi_job.pk)]['timeout_seconds'], 1800)

        legacy_machine, legacy_token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-SOFTWARE-TIMEOUT-LEGACY', machine_id=str(uuid.uuid4()),
        )
        legacy_machine.status = AgentMachine.STATUS_ONLINE
        legacy_machine.last_seen_at = timezone.now()
        legacy_machine.save(update_fields=['status', 'last_seen_at'])
        legacy_job = AgentJob.objects.create(
            endpoint=legacy_machine, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            payload={'package_id': 'legacy-timeout-test'},
        )
        with override_settings(NIGHTOWL_SOFTWARE_INSTALL_ENABLED=True,
                               NIGHTOWL_APPROVED_SOFTWARE_IDS=('legacy-timeout-test',)), \
                patch('agents.internal_jobs.internal_capability', return_value=True):
            response = self.client_class(HTTP_AUTHORIZATION='Bearer ' + legacy_token).get(
                reverse('agent-jobs-pull'),
            )
        self.assertEqual(response.status_code, 200, response.content)
        pulled_legacy = next(item for item in response.json()['jobs'] if item['id'] == str(legacy_job.pk))
        self.assertEqual(pulled_legacy['timeout_seconds'], 300)

    def test_profile_three_requires_explicit_agent_capability_before_materialization(self):
        from .software_operation_contract import SoftwareOperationBlocked
        from .software_execution_profiles import normalize_execution_profile

        profile = normalize_execution_profile({
            'schema_version': 3,
            'install': {'method': 'exe', 'arguments': ['/quiet'], 'timeout_seconds': 120,
                        'accepted_exit_codes': [0], 'reboot_exit_codes': []},
            'update': None, 'uninstall': None,
            'detection': {'mode': 'all', 'checks': [
                {'method': 'file_version', 'path': r'%ProgramFiles%\Vendor\Product\app.exe',
                 'version_field': 'product_version'},
                {'method': 'windows_service', 'service_name': 'VendorService', 'expected_status': 'any'},
            ]},
            'expected_version': '1.0.0', 'reboot_behavior': 'report_only',
        }, 'exe')
        self.package.package_type = SoftwarePackageRecord.TYPE_EXE
        self.package.execution_profile = profile
        self.package.execution_profile_revision = 1
        self.package.execution_profile_sha256 = execution_profile_digest(profile)
        self.package.execution_profile_artifact_sha256 = self.package.sha256
        self.package.execution_profile_artifact_revision = self.package.artifact_revision
        self.package.execution_profile_status = 'approved'
        self.package.execution_profile_approved_at = timezone.now()
        self.package.execution_profile_approved_by = self.operator
        self.package.save()
        machine, _token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-SOFTWARE-PROFILE-CAP', machine_id=str(uuid.uuid4()),
        )
        machine.status = AgentMachine.STATUS_ONLINE
        machine.last_seen_at = timezone.now()
        machine.save(update_fields=['status', 'last_seen_at'])
        only_operation_cap = lambda _machine, capability: capability != 'software_operation_profile:3'
        with patch('agents.software_operation_contract.internal_capability', side_effect=only_operation_cap), \
                patch('agents.software_operation_contract._artifact_matches', return_value=True):
            with self.assertRaisesMessage(SoftwareOperationBlocked, 'agent_profile_capability_unconfirmed'):
                create_software_operation_job(self.operator, machine.pk, self.package.pk, 'install', str(uuid.uuid4()))
        with patch('agents.software_operation_contract.internal_capability', return_value=True), \
                patch('agents.software_operation_contract._artifact_matches', return_value=True):
            operation, created = create_software_operation_job(
                self.operator, machine.pk, self.package.pk, 'install', str(uuid.uuid4()),
            )
        self.assertTrue(created)
        self.assertEqual(operation.snapshot['package']['profile']['schema_version'], 3)


class SoftwareOperationSerializedAgentAckTests(TestCase):
    """Exercise the JSON shape emitted by JobExecutionResult/LimitResult through the ACK API."""

    def setUp(self):
        self.operator = get_user_model().objects.create_superuser('software-ack-admin')
        self.machine, token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-SOFTWARE-ACK', machine_id=str(uuid.uuid4()),
        )
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.last_seen_at = timezone.now()
        self.machine.save(update_fields=['status', 'last_seen_at'])
        self.agent = self.client_class(HTTP_AUTHORIZATION='Bearer ' + token)
        now = timezone.now()
        self.product_code = '{11111111-2222-3333-4444-555555555555}'
        self.profile = {
            'schema_version': 1,
            'install': {'method': 'msi', 'arguments': [], 'product_code': self.product_code},
            'update': {'method': 'msi_upgrade', 'arguments': []},
            'uninstall': {'method': 'msi_product_code', 'product_code': self.product_code},
            'detection': {'method': 'msi_product_code', 'product_code': self.product_code},
            'expected_version': '2.3.4.0',
            'reboot_behavior': 'report_only',
        }
        self.package = SoftwarePackageRecord.objects.create(
            friendly_name='Synthetic MSI ACK', package_type=SoftwarePackageRecord.TYPE_MSI,
            artifact_key='synthetic/ack.msi', sha256='a' * 64, size_bytes=42,
            approval_status=SoftwarePackageRecord.STATUS_APPROVED, approved_at=now, approved_by=self.operator,
            execution_profile=self.profile, execution_profile_revision=1,
            execution_profile_sha256=execution_profile_digest(self.profile),
            execution_profile_artifact_sha256='a' * 64, execution_profile_artifact_revision=1,
            execution_profile_status='approved', execution_profile_approved_at=now,
            execution_profile_approved_by=self.operator,
        )

    def _create_dispatched_job(self, operation):
        with patch('agents.software_operation_contract.internal_capability', return_value=True), \
                patch('agents.software_operation_contract._artifact_matches', return_value=True):
            record, created = create_software_operation_job(
                self.operator, self.machine.pk, self.package.pk, operation, str(uuid.uuid4()),
            )
        self.assertTrue(created)
        job = record.job
        job.status = AgentJob.STATUS_SENT
        job.dispatched_at = timezone.now()
        job.save(update_fields=['status', 'dispatched_at'])
        return job

    def _serialized_agent_result(self, job, status, *, exit_code=0, reboot_pending=False, error_code=''):
        snapshot = job.payload
        if status == AgentJob.STATUS_COMPLETED:
            output = {
                'schema_version': 2,
                'operation_id': snapshot['operation_id'], 'operation': snapshot['operation'],
                'request_id': snapshot['request_id'], 'package_uuid': snapshot['package_uuid'],
                'artifact_sha256': snapshot['artifact_sha256'], 'artifact_revision': snapshot['artifact_revision'],
                'profile_revision': snapshot['profile_revision'], 'profile_sha256': snapshot['profile_sha256'],
                'phase': 'verified', 'verified': True, 'success': True, 'exit_code': exit_code,
                'reboot_pending': reboot_pending,
                'evidence': {
                    'method': 'msi_product_code', 'product_code': self.product_code,
                    'version': '' if snapshot['operation'] == 'uninstall' else '2.3.4',
                    'installed': snapshot['operation'] != 'uninstall',
                },
            }
        else:
            output = {
                'schema_version': 2,
                'operation_id': snapshot['operation_id'], 'operation': snapshot['operation'],
                'request_id': snapshot['request_id'], 'package_uuid': snapshot['package_uuid'],
                'artifact_sha256': snapshot['artifact_sha256'], 'artifact_revision': snapshot['artifact_revision'],
                'profile_revision': snapshot['profile_revision'], 'profile_sha256': snapshot['profile_sha256'],
                'phase': 'msiexec', 'verified': False, 'success': False, 'error_code': error_code,
                'exit_code': exit_code, 'reboot_pending': False,
                'evidence': {'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False},
            }
        # This is the serialized result wrapper produced by JobExecutor.LimitResult.
        return {
            'job_id': str(job.pk), 'status': status,
            'started_at': timezone.now().isoformat(), 'finished_at': timezone.now().isoformat(),
            'duration_seconds': 1.25, 'exit_code': exit_code if status == AgentJob.STATUS_COMPLETED else 1,
            'stdout': '', 'stderr': '', 'error_message': '',
            'result': {
                'output': output, 'output_truncated': False,
                'agent_version': '0.1.1.0-rc48', 'machine_id': self.machine.machine_id,
            },
        }

    def _post_result(self, body, result_id):
        return self.agent.post(
            reverse('agent-jobs-result'), data=json.dumps(body), content_type='application/json',
            HTTP_IDEMPOTENCY_KEY=result_id,
        )

    def test_serialized_agent_envelope_accepts_install_update_uninstall_and_reboot_pending(self):
        for operation, exit_code, reboot in (
            ('install', 3010, True), ('update', 0, False), ('uninstall', 0, False),
        ):
            with self.subTest(operation=operation):
                job = self._create_dispatched_job(operation)
                result_id = f'job-{job.pk}-completed'
                response = self._post_result(self._serialized_agent_result(
                    job, AgentJob.STATUS_COMPLETED, exit_code=exit_code, reboot_pending=reboot,
                ), result_id)
                self.assertEqual(response.status_code, 200, response.content)
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
                self.assertEqual(job.result['agent_version'], '0.1.1.0-rc48')
                self.assertEqual(job.error_code, '')

    def test_serialized_agent_failure_propagates_error_code_and_rejects_invalid_code(self):
        job = self._create_dispatched_job('install')
        result_id = f'job-{job.pk}-failed'
        body = self._serialized_agent_result(
            job, AgentJob.STATUS_FAILED, exit_code=1603, error_code='SOFTWARE_MSI_EXIT_FAILED',
        )
        invalid = json.loads(json.dumps(body))
        invalid['result']['output']['error_code'] = 'bad code'
        rejected = self._post_result(invalid, result_id + '-invalid')
        self.assertEqual(rejected.status_code, 400, rejected.content)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_SENT)

        accepted = self._post_result(body, result_id)
        self.assertEqual(accepted.status_code, 200, accepted.content)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(job.error_code, 'SOFTWARE_MSI_EXIT_FAILED')

    def test_serialized_agent_ack_replay_is_idempotent(self):
        job = self._create_dispatched_job('install')
        result_id = f'job-{job.pk}-completed'
        body = self._serialized_agent_result(job, AgentJob.STATUS_COMPLETED)
        first = self._post_result(body, result_id)
        self.assertEqual(first.status_code, 200, first.content)
        replay = self._post_result(body, result_id)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertTrue(replay.json().get('duplicate'))
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

    def _configure_exe_package(self):
        from .software_execution_profiles import normalize_execution_profile
        profile = normalize_execution_profile({
            'schema_version': 2,
            'install': {
                'method': 'exe', 'arguments': ['/quiet'], 'timeout_seconds': 1800,
                'accepted_exit_codes': [0, 3010], 'reboot_exit_codes': [3010],
            },
            'update': {
                'method': 'vendor_exe', 'arguments': ['/update'], 'timeout_seconds': 120,
                'accepted_exit_codes': [0], 'reboot_exit_codes': [],
            },
            'uninstall': {
                'method': 'vendor_exe', 'arguments': ['/remove'], 'timeout_seconds': 120,
                'accepted_exit_codes': [0], 'reboot_exit_codes': [],
                'executable_path': r'%ProgramFiles%\Vendor\App\uninstall.exe',
            },
            'detection': {
                'method': 'registry_value', 'hive': 'HKLM', 'view': 'registry64',
                'key': r'SOFTWARE\Vendor\Product', 'value_name': 'DisplayVersion',
            },
            'expected_version': '2.3.4.0', 'reboot_behavior': 'report_only',
        }, 'exe')
        self.package.package_type = SoftwarePackageRecord.TYPE_EXE
        self.package.execution_profile = profile
        self.package.execution_profile_revision = 2
        self.package.execution_profile_sha256 = execution_profile_digest(profile)
        self.package.execution_profile_artifact_sha256 = self.package.sha256
        self.package.execution_profile_artifact_revision = self.package.artifact_revision
        self.package.execution_profile_status = 'approved'
        self.package.execution_profile_approved_at = timezone.now()
        self.package.execution_profile_approved_by = self.operator
        self.package.save(update_fields=[
            'package_type', 'execution_profile', 'execution_profile_revision', 'execution_profile_sha256',
            'execution_profile_artifact_sha256', 'execution_profile_artifact_revision', 'execution_profile_status',
            'execution_profile_approved_at', 'execution_profile_approved_by',
        ])

    def _serialized_exe_result(self, job, status, *, exit_code=0, reboot_pending=False, error_code=''):
        snapshot = job.payload
        evidence = {
            'method': 'registry_value',
            'identity': r'HKLM/registry64/SOFTWARE\Vendor\Product/DisplayVersion',
            'state': 'absent' if snapshot['operation'] == 'uninstall' else 'present',
            'version': '' if snapshot['operation'] == 'uninstall' else '2.3.4',
            'installed': snapshot['operation'] != 'uninstall',
        }
        completed = status == AgentJob.STATUS_COMPLETED
        output = {
            'schema_version': 2, 'operation_id': snapshot['operation_id'],
            'operation': snapshot['operation'], 'request_id': snapshot['request_id'],
            'package_uuid': snapshot['package_uuid'], 'artifact_sha256': snapshot['artifact_sha256'],
            'artifact_revision': snapshot['artifact_revision'], 'profile_revision': snapshot['profile_revision'],
            'profile_sha256': snapshot['profile_sha256'], 'phase': 'verified' if completed else 'exe',
            'verified': completed, 'success': completed,
            'exit_code': exit_code if completed else 1, 'reboot_pending': reboot_pending if completed else False,
            'evidence': evidence if completed else {
                'method': 'exe', 'identity': '', 'state': 'unknown', 'version': '', 'installed': False,
            },
        }
        if not completed:
            output['error_code'] = error_code
        return {
            'job_id': str(job.pk), 'status': status,
            'started_at': timezone.now().isoformat(), 'finished_at': timezone.now().isoformat(),
            'duration_seconds': 1.25, 'exit_code': exit_code if completed else 1,
            'stdout': '', 'stderr': '', 'error_message': '',
            'result': {'output': output, 'output_truncated': False,
                       'agent_version': '0.1.1.0-rc49-test', 'machine_id': self.machine.machine_id},
        }

    def test_exe_serialized_agent_envelope_accepts_operations_reboot_failure_and_replay(self):
        self._configure_exe_package()
        for operation, exit_code, reboot in (
            ('install', 3010, True), ('update', 0, False), ('uninstall', 0, False),
        ):
            with self.subTest(operation=operation):
                job = self._create_dispatched_job(operation)
                body = self._serialized_exe_result(job, AgentJob.STATUS_COMPLETED,
                                                   exit_code=exit_code, reboot_pending=reboot)
                result_id = f'exe-{job.pk}-completed'
                response = self._post_result(body, result_id)
                self.assertEqual(response.status_code, 200, response.content)
                replay = self._post_result(body, result_id)
                self.assertEqual(replay.status_code, 200, replay.content)
                self.assertTrue(replay.json().get('duplicate'))
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
                self.assertEqual(job.timeout_seconds, 1800 if operation == 'install' else 120)

        failure_job = self._create_dispatched_job('update')
        failure = self._post_result(self._serialized_exe_result(
            failure_job, AgentJob.STATUS_FAILED, exit_code=1603, error_code='SOFTWARE_EXE_EXIT_NOT_ACCEPTED',
        ), f'exe-{failure_job.pk}-failed')
        self.assertEqual(failure.status_code, 200, failure.content)
        failure_job.refresh_from_db()
        self.assertEqual(failure_job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(failure_job.error_code, 'SOFTWARE_EXE_EXIT_NOT_ACCEPTED')

    def test_versionless_msi_install_accepts_product_identity_and_presence(self):
        self.package.execution_profile = self.package.execution_profile | {'expected_version': ''}
        self.package.execution_profile_sha256 = execution_profile_digest(self.package.execution_profile)
        self.package.save(update_fields=['execution_profile', 'execution_profile_sha256'])
        job = self._create_dispatched_job('install')
        result = self._serialized_agent_result(job, AgentJob.STATUS_COMPLETED)
        response = self._post_result(result, f'versionless-{job.pk}-completed')
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

    def test_schema_three_combined_evidence_requires_every_check_and_target_version(self):
        from .software_execution_profiles import normalize_execution_profile

        product = '11111111-2222-3333-4444-555555555555'
        profile = normalize_execution_profile({
            'schema_version': 3,
            'install': {'method': 'msi', 'arguments': [], 'product_code': product},
            'update': {'method': 'msi_upgrade', 'arguments': []},
            'uninstall': {'method': 'msi_product_code', 'product_code': product},
            'detection': {'mode': 'all', 'checks': [
                {'method': 'msi_product_code', 'product_code': product},
                {'method': 'registry_value', 'hive': 'HKLM', 'view': 'registry64',
                 'key': r'SOFTWARE\Vendor\Combined', 'value_name': 'DisplayVersion'},
                {'method': 'windows_service', 'service_name': 'VendorService', 'expected_status': 'any'},
            ]},
            'expected_version': '2.3.4.0', 'reboot_behavior': 'report_only',
        }, 'msi')
        self.package.execution_profile = profile
        self.package.execution_profile_sha256 = execution_profile_digest(profile)
        self.package.save(update_fields=['execution_profile', 'execution_profile_sha256'])
        job = self._create_dispatched_job('install')
        result = self._serialized_agent_result(job, AgentJob.STATUS_COMPLETED)
        result['result']['output']['evidence'] = [
            {'method': 'msi_product_code', 'identity': product.upper(), 'state': 'present',
             'version': '2.3.4', 'installed': True},
            {'method': 'registry_value', 'identity': r'HKLM/registry64/SOFTWARE\Vendor\Combined/DisplayVersion',
             'state': 'present', 'version': '2.3.4', 'installed': True},
            {'method': 'windows_service', 'identity': 'VendorService', 'state': 'running',
             'version': '', 'installed': True},
        ]
        response = self._post_result(result, f'combined-{job.pk}-completed')
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)

        bad_job = self._create_dispatched_job('update')
        bad = self._serialized_agent_result(bad_job, AgentJob.STATUS_COMPLETED)
        bad['result']['output']['evidence'] = list(result['result']['output']['evidence'])
        bad['result']['output']['evidence'][1]['version'] = '2.3.3'
        rejected = self._post_result(bad, f'combined-{bad_job.pk}-wrong-version')
        self.assertEqual(rejected.status_code, 400, rejected.content)
        bad_job.refresh_from_db()
        self.assertEqual(bad_job.status, AgentJob.STATUS_SENT)
