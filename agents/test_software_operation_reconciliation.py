import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    AgentJob, AgentMachine, AuditEvent, InventorySnapshot, SoftwareOperationReconciliation,
    SoftwarePackageOperation, SoftwarePackageRecord,
)
from .software_operation_reconciliation import (
    SoftwareReconciliationBlocked, reconcile_software_operation,
)


class SoftwareOperationReconciliationTests(TestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser('software-reconcile-operator')
        self.machine, self.agent_token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-SOFTWARE-RECONCILE', machine_id=str(uuid.uuid4()),
        )
        self.package = SoftwarePackageRecord.objects.create(
            friendly_name='WinSCP 6.7.2', package_type=SoftwarePackageRecord.TYPE_EXE,
            version='6.7.2', sha256='a' * 64, artifact_revision=1,
            metadata={'publisher': 'Martin Prikryl'},
        )
        self.finished = timezone.now() - timedelta(minutes=10)
        self.job = AgentJob.objects.create(
            endpoint=self.machine, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            status=AgentJob.STATUS_FAILED, error_code='SOFTWARE_INSTALLED_STATE_UNCONFIRMED',
            finished_at=self.finished, result_received_at=self.finished,
            exit_code=0, result={'output': {
                'schema_version': 2,
                'operation_id': 'operation-pending', 'operation': 'install', 'request_id': 'request-pending',
                'package_uuid': 'package-pending', 'artifact_sha256': 'a' * 64,
                'artifact_revision': 1, 'profile_revision': 1, 'profile_sha256': 'b' * 64,
                'phase': 'verification', 'success': False, 'verified': False, 'exit_code': 0,
                'error_code': 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED',
            }, 'output_truncated': False, 'machine_id': 'machine-pending', 'agent_version': 'test'},
        )
        profile = {
            'schema_version': 2,
            'install': {'accepted_exit_codes': [0], 'reboot_exit_codes': []},
            'expected_version': '6.7.2.0',
            'detection': {'method': 'file_version', 'path': r'%ProgramFiles(x86)%\WinSCP\WinSCP.exe',
                          'version_field': 'product_version'},
        }
        self.operation = SoftwarePackageOperation.objects.create(
            request_id=uuid.uuid4(), job=self.job, endpoint=self.machine,
            endpoint_uuid_snapshot=self.machine.pk, machine_id_snapshot=self.machine.machine_id,
            package=self.package, operation='install', artifact_sha256='a' * 64,
            artifact_revision=1, profile_revision=1, profile_sha256='b' * 64,
            authorization='agents.use_homologated_operations',
            snapshot={'package': {'profile': profile, 'package_type': 'exe'}},
        )
        self.job.result['machine_id'] = self.machine.machine_id
        self.job.result['output'].update({
            'operation_id': str(self.operation.pk), 'operation': self.operation.operation,
            'request_id': str(self.operation.request_id), 'package_uuid': str(self.operation.package_id),
            'artifact_sha256': self.operation.artifact_sha256,
            'artifact_revision': self.operation.artifact_revision,
            'profile_revision': self.operation.profile_revision, 'profile_sha256': self.operation.profile_sha256,
        })
        from .software_operation_contract import software_operation_payload
        self.job.payload = software_operation_payload(self.operation)
        self.job.save(update_fields=['result', 'payload'])

    def _inventory(self, items, *, at=None, machine_id=None, observed=True, status='heartbeat'):
        at = at or timezone.now()
        raw = {'snapshot_source': status, 'machine_id': machine_id or self.machine.machine_id}
        if status == 'heartbeat':
            raw['heartbeat_inventory'] = {
                'observed_at': at.isoformat(),
                'observed_fields': ['installed_software'] if observed else [],
                'unknown_fields': [] if observed else ['installed_software'],
            }
        elif status == 'collection':
            raw['inventory_observations'] = {'software': {
                'status': 'available' if observed else 'partial',
                'last_success_at': at.isoformat() if observed else None,
            }}
            raw['collections'] = {'software': {
                'collected_at': at.isoformat(), 'installed_software': items,
            }}
        return InventorySnapshot.objects.create(
            machine=self.machine, collected_at=at, received_at=at,
            hostname=self.machine.hostname, installed_software=items, raw_payload=raw,
        )

    def test_authenticated_post_job_inventory_reconciles_without_mutating_original_job(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        original = (self.job.status, self.job.error_code, self.job.exit_code, self.job.result.copy(), self.job.finished_at)
        record, created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertTrue(created)
        self.assertEqual(record.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)
        self.assertEqual(record.evidence['source'], 'authenticated_heartbeat')
        self.assertEqual(record.evidence['observed']['version'], '6.7.2')
        self.assertEqual(record.evidence['package_version'], '6.7.2.0')
        self.assertEqual(AuditEvent.objects.filter(event_type='software_package.operation_reconciled').count(), 1)
        self.job.refresh_from_db()
        self.assertEqual((self.job.status, self.job.error_code, self.job.exit_code, self.job.result, self.job.finished_at), original)
        replay, created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertFalse(created)
        self.assertEqual(replay.pk, record.pk)
        self.assertEqual(SoftwareOperationReconciliation.objects.count(), 1)

    def test_wrong_version_is_recorded_as_target_not_reached(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.1', 'publisher': 'Martin Prikryl'}])
        record, _created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertEqual(record.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_NOT_REACHED)
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}],
                        at=timezone.now() + timedelta(seconds=1))
        reached, created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertTrue(created)
        self.assertEqual(reached.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)
        record.refresh_from_db()
        self.assertEqual(record.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_NOT_REACHED)
        self.assertEqual(SoftwareOperationReconciliation.objects.filter(operation=self.operation).count(), 2)

    def test_incomplete_or_pre_operation_inventory_is_not_accepted(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}], observed=False)
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_reconciliation_inventory_incomplete'):
            reconcile_software_operation(self.operator, self.operation.pk)
        InventorySnapshot.objects.all().delete()
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}],
                        at=self.finished - timedelta(minutes=1))
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_reconciliation_inventory_missing'):
            reconcile_software_operation(self.operator, self.operation.pk)

    def test_heartbeat_projection_with_inherited_stale_software_is_not_evidence(self):
        snapshot = self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        snapshot.raw_payload['heartbeat_inventory']['inherited'] = {
            'installed_software': {'source': 'previous_snapshot', 'collected_at': self.finished.isoformat()},
        }
        snapshot.save(update_fields=['raw_payload'])
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_reconciliation_inventory_incomplete'):
            reconcile_software_operation(self.operator, self.operation.pk)

    def test_authenticated_collection_requires_software_collection_timestamp_after_job(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}],
                        status='collection')
        record, _created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertEqual(record.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)

    def test_legacy_profile_path_and_target_version_reconcile_without_unfrozen_publisher(self):
        self.package.friendly_name = 'WinSCP 6.7.2 - EXE'
        self.package.metadata = {'detected_format': 'exe'}
        self.package.save(update_fields=['friendly_name', 'metadata'])
        self._inventory([{
            'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl',
            'install_location': 'C:\\Program Files (x86)\\WinSCP\\',
        }])

        record, created = reconcile_software_operation(self.operator, self.operation.pk)

        self.assertTrue(created)
        self.assertEqual(record.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)
        self.assertEqual(record.evidence['identity_method'], 'frozen_file_version_install_location')
        self.assertEqual(record.evidence['observed']['version'], '6.7.2')

    def test_legacy_profile_path_fallback_rejects_ambiguous_install_locations(self):
        self.package.metadata = {'detected_format': 'exe'}
        self.package.save(update_fields=['metadata'])
        self._inventory([
            {'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl',
             'install_location': 'C:\\Program Files (x86)\\WinSCP\\'},
            {'name': 'WinSCP 6.7.2 (copy)', 'version': '6.7.2', 'publisher': 'Martin Prikryl',
             'install_location': 'C:\\Program Files (x86)\\WinSCP\\'},
        ])

        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_reconciliation_identity_ambiguous'):
            reconcile_software_operation(self.operator, self.operation.pk)

    def test_newer_incomplete_heartbeat_does_not_hide_complete_post_job_inventory(self):
        complete = self._inventory(
            [{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}],
            status='collection', at=timezone.now() - timedelta(seconds=2),
        )
        self._inventory(
            [{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}],
            observed=False, at=timezone.now(),
        )
        record, _created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertEqual(record.outcome, SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)
        self.assertEqual(record.evidence['inventory_snapshot_id'], str(complete.pk))
        self.assertEqual(record.evidence['source'], 'authenticated_software_collection')

    def test_operation_job_payload_must_match_canonical_snapshot(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        self.job.payload = self.job.payload | {'operation_id': str(uuid.uuid4())}
        self.job.save(update_fields=['payload'])
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_operation_payload_mismatch'):
            reconcile_software_operation(self.operator, self.operation.pk)

    def test_conflicting_identity_and_ambiguous_inventory_are_rejected(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Other Publisher'}])
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_reconciliation_publisher_conflict'):
            reconcile_software_operation(self.operator, self.operation.pk)
        InventorySnapshot.objects.all().delete()
        self._inventory([
            {'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'},
            {'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'},
        ])
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_reconciliation_identity_ambiguous'):
            reconcile_software_operation(self.operator, self.operation.pk)

    def test_job_reason_and_machine_identity_are_revalidated(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        self.job.error_code = 'SOFTWARE_EXE_EXIT_NOT_ACCEPTED'
        self.job.save(update_fields=['error_code'])
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_operation_not_inconclusive'):
            reconcile_software_operation(self.operator, self.operation.pk)
        self.job.error_code = 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED'
        self.job.save(update_fields=['error_code'])
        self.machine.machine_id = str(uuid.uuid4())
        self.machine.save(update_fields=['machine_id'])
        with self.assertRaisesMessage(SoftwareReconciliationBlocked, 'software_operation_identity_mismatch'):
            reconcile_software_operation(self.operator, self.operation.pk)

    def test_api_requires_operator_authorization_and_preserves_job_history(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        url = reverse('software-operation-reconcile', args=[self.operation.pk])
        unauthorized = get_user_model().objects.create_user('software-reconcile-denied', is_active=True)
        self.client.force_login(unauthorized)
        self.assertEqual(self.client.post(url, data='{}', content_type='application/json').status_code, 403)
        self.client.force_login(self.operator)
        response = self.client.post(url, data='{}', content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['job_id'], str(self.job.pk))
        self.assertTrue(response.json()['job_history_preserved'])
        detail = self.client.get(url)
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()['reconciliation']['id'], response.json()['reconciliation_id'])
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, AgentJob.STATUS_FAILED)

    def test_authenticated_agent_reads_only_its_latest_reconciliation_decision(self):
        url = reverse('agent-software-operation-reconciliation', args=[self.operation.pk])
        pending = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {self.agent_token}')
        self.assertEqual(pending.status_code, 200, pending.content)
        self.assertIsNone(pending.json()['reconciliation'])
        self.assertEqual(pending.json()['job_id'], str(self.job.pk))
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        record, _created = reconcile_software_operation(self.operator, self.operation.pk)
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {self.agent_token}')
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body['operation_id'], str(self.operation.pk))
        self.assertEqual(body['job_id'], str(self.job.pk))
        self.assertEqual(body['package_id'], str(self.package.pk))
        self.assertEqual(body['machine_id'], self.machine.machine_id)
        self.assertEqual(body['reconciliation'], {
            'id': str(record.pk), 'outcome': SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED,
            'evidence_sha256': record.evidence_sha256,
        })

    def test_authenticated_agent_cannot_read_another_endpoints_decision(self):
        other, token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-OTHER-SOFTWARE-RECONCILE', machine_id=str(uuid.uuid4()),
        )
        url = reverse('agent-software-operation-reconciliation', args=[self.operation.pk])
        response = self.client.get(url, HTTP_AUTHORIZATION=f'Bearer {token}')
        self.assertEqual(response.status_code, 404)
        self.assertNotEqual(other.pk, self.machine.pk)

    def test_agent_get_returns_only_the_latest_reconciliation(self):
        self._inventory([{'name': 'WinSCP 6.7.1', 'version': '6.7.1', 'publisher': 'Martin Prikryl'}])
        first, _created = reconcile_software_operation(self.operator, self.operation.pk)
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}],
                        at=timezone.now() + timedelta(seconds=1))
        latest, _created = reconcile_software_operation(self.operator, self.operation.pk)
        self.assertNotEqual(first.pk, latest.pk)
        response = self.client.get(
            reverse('agent-software-operation-reconciliation', args=[self.operation.pk]),
            HTTP_AUTHORIZATION=f'Bearer {self.agent_token}',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['reconciliation']['id'], str(latest.pk))
        self.assertEqual(response.json()['reconciliation']['outcome'],
                         SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)

    def test_agent_get_fails_closed_on_corrupt_reconciliation_binding(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        record, _created = reconcile_software_operation(self.operator, self.operation.pk)
        SoftwareOperationReconciliation.objects.filter(pk=record.pk).update(
            machine_id_snapshot=str(uuid.uuid4()),
        )
        response = self.client.get(
            reverse('agent-software-operation-reconciliation', args=[self.operation.pk]),
            HTTP_AUTHORIZATION=f'Bearer {self.agent_token}',
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'reconciliation_binding_invalid')

    def test_agent_get_fails_closed_when_evidence_digest_no_longer_matches(self):
        self._inventory([{'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl'}])
        record, _created = reconcile_software_operation(self.operator, self.operation.pk)
        corrupted = dict(record.evidence, observed=dict(record.evidence['observed'], version='9.9.9'))
        SoftwareOperationReconciliation.objects.filter(pk=record.pk).update(evidence=corrupted)
        response = self.client.get(
            reverse('agent-software-operation-reconciliation', args=[self.operation.pk]),
            HTTP_AUTHORIZATION=f'Bearer {self.agent_token}',
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'reconciliation_binding_invalid')


class SoftwareOperationReconciliationPostgreSQLConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_concurrent_reconciliation_records_one_audited_decision(self):
        if connection.vendor != 'postgresql':
            self.skipTest('This concurrency contract requires PostgreSQL row-level locks.')
        fixture = SoftwareOperationReconciliationTests(methodName='runTest')
        fixture.setUp()
        fixture._inventory([{
            'name': 'WinSCP 6.7.2', 'version': '6.7.2', 'publisher': 'Martin Prikryl',
        }])
        operation_id = fixture.operation.pk
        actor_id = fixture.operator.pk

        def reconcile_once(_index):
            close_old_connections()
            try:
                actor = get_user_model().objects.get(pk=actor_id)
                record, created = reconcile_software_operation(actor, operation_id)
                return record.pk, created
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(reconcile_once, range(2)))
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual(sum(created for _record_id, created in results), 1)
        self.assertEqual(SoftwareOperationReconciliation.objects.filter(operation_id=operation_id).count(), 1)
        self.assertEqual(AuditEvent.objects.filter(event_type='software_package.operation_reconciled').count(), 1)
