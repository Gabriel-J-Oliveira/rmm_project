import json
import tempfile
import uuid
from datetime import timedelta

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs7
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from django.urls import reverse
from django.contrib.auth import get_user_model

from .internal_jobs import validate_internal_payload
from .models import (AgentMachine, AgentJob, AuditEvent, InventorySnapshot,
                     SoftwarePublisherGrant, SoftwarePublisherPolicyRevision,
                     SoftwarePublisherRecord, SoftwarePublisherPolicyReconciliationState)
from .software_publisher_policy import (POLICY_PURPOSE, build_policy_payload,
    campaign_operation_policy_snapshot, canonical_json, endpoint_policy_sync_status, operation_policy_snapshot,
    operation_policy_snapshot_still_authorized, reconcile_publisher_policy_sync,
    reconcile_policy_sync_heartbeat, sign_policy_payload, verify_policy_signature,
    PublisherPolicyError)


class PublisherPolicyContractTests(TestCase):
    def setUp(self):
        self.machine, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PUBLISHER', machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE)
        self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.private_pem = self.private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='test-publisher-key',
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM='')
    def test_separate_signing_domain_and_strict_signed_policy_contract(self):
        from django.test import override_settings as override
        with override(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=self.private_pem):
            payload = build_policy_payload(self.machine, 1)
            envelope = sign_policy_payload(payload)
        public_pem = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        self.assertTrue(verify_policy_signature(envelope, public_pem))
        self.assertEqual(payload['purpose'], POLICY_PURPOSE)
        job_payload = {'schema_version': 1, 'revision_id': str(uuid.uuid4()), 'sequence': 1,
                       'policy_sha256': envelope['policy_sha256'], 'envelope': envelope}
        self.assertEqual(validate_internal_payload('sync_software_publisher_policy', job_payload), job_payload)
        invalid = {**job_payload, 'envelope': {**envelope, 'payload': {
            **payload, 'publishers': [{'certificate_sha256': 'a' * 64, 'operations': [['nested']]}]}}}
        with self.assertRaisesRegex(ValueError, 'invalid_publisher_policy'):
            validate_internal_payload('sync_software_publisher_policy', invalid)
        tampered = {**envelope, 'payload': {**payload, 'sequence': 2}}
        self.assertFalse(verify_policy_signature(tampered, public_pem))

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='test-publisher-key',
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM='')
    def test_protected_env_escaped_newlines_sign_with_matching_public_key(self):
        from django.test import override_settings as override
        escaped_pem = self.private_pem.replace('\n', r'\n')
        with override(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=escaped_pem):
            envelope = sign_policy_payload(build_policy_payload(self.machine, 1))
        public_pem = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        self.assertTrue(verify_policy_signature(envelope, public_pem))

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='test-publisher-key',
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM='',
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PATH='')
    def test_protected_key_file_signs_with_matching_public_key(self):
        from django.test import override_settings as override
        with tempfile.TemporaryDirectory() as directory:
            key_path = f'{directory}/publisher-policy-private.pem'
            with open(key_path, 'w', encoding='ascii') as handle:
                handle.write(self.private_pem)
            with override(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PATH=key_path):
                envelope = sign_policy_payload(build_policy_payload(self.machine, 1))
        public_pem = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()
        self.assertTrue(verify_policy_signature(envelope, public_pem))

    def test_policy_revision_content_cannot_be_updated_or_deleted(self):
        now = timezone.now()
        revision = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=1,
            envelope={'payload': {'sequence': 1}}, policy_sha256='a' * 64,
            signature_b64='synthetic-signature', signing_key_id='test', issued_at=now,
            expires_at=now + timedelta(hours=1), reason='test')
        revision.sequence = 2
        with self.assertRaisesRegex(ValueError, 'immutable'):
            revision.save(update_fields=['sequence'])
        with self.assertRaises(ValidationError):
            revision.delete()
        with self.assertRaises(ValidationError):
            SoftwarePublisherPolicyRevision.objects.filter(pk=revision.pk).update(sequence=2)
        with self.assertRaises(ValidationError):
            SoftwarePublisherPolicyRevision.objects.filter(pk=revision.pk).delete()

    def test_new_agents_and_missing_roots_remain_fail_closed_by_default(self):
        self.assertFalse(settings.NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED)
        self.assertEqual(endpoint_policy_sync_status(self.machine)['state'], 'offline')
        self.assertFalse(endpoint_policy_sync_status(self.machine).get('sync_capability_confirmed', False))

    def test_sync_capability_indicator_requires_recent_identity_and_version_matched_heartbeat(self):
        now = timezone.now()
        self.machine.agent_version = '1.2.3'
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['agent_version', 'status'])
        fresh = InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, received_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent_version': self.machine.agent_version,
                         'agent': {'capabilities': ['software_publisher_policy_sync:1'],
                                   'software_publisher_policy': {'state': 'not_managed'}}})
        self.assertTrue(endpoint_policy_sync_status(self.machine, now=now, heartbeat=fresh)['sync_capability_confirmed'])
        self.assertFalse(endpoint_policy_sync_status(
            self.machine, now=now + timedelta(minutes=16), heartbeat=fresh).get('sync_capability_confirmed', False))
        fresh.raw_payload['machine_id'] = str(uuid.uuid4())
        self.assertFalse(endpoint_policy_sync_status(self.machine, now=now, heartbeat=fresh)['sync_capability_confirmed'])

    def test_old_agent_legacy_pin_mode_and_revocation_are_distinct(self):
        now = timezone.now()
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.agent_version = 'central-policy-agent'
        self.machine.save(update_fields=['status', 'agent_version'])
        InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent': {'software_publisher_policy': {'state': 'not_managed'}}})
        self.assertEqual(operation_policy_snapshot(self.machine, 'msi', 'install'), {'mode': 'legacy'})

        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Synthetic Publisher', certificate_pem='public-only-test-data',
            fingerprint_sha256='a' * 64, subject='CN=Test', issuer='CN=Test CA', serial_number='01',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        grant = SoftwarePublisherGrant.objects.create(
            publisher=publisher, scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        revision = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=1,
            envelope={'payload': {'publishers': [{'certificate_sha256': 'a' * 64,
                                                   'operations': ['msi:install']}]}},
            policy_sha256='b' * 64, signature_b64='synthetic-signature', signing_key_id='test',
            issued_at=now, expires_at=now + timedelta(hours=20),
            status=SoftwarePublisherPolicyRevision.STATUS_APPLIED, applied_sha256='b' * 64)
        InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent_version': self.machine.agent_version,
                         'agent': {'capabilities': ['software_publisher_policy_sync:1'],
                                   'software_publisher_policy': {'state': 'current',
                             'endpoint_uuid': str(self.machine.pk), 'sequence': 1,
                             'policy_sha256': revision.policy_sha256,
                             'expires_at': revision.expires_at.isoformat()}}})
        self.assertEqual(endpoint_policy_sync_status(self.machine)['state'], 'current')
        self.assertEqual(operation_policy_snapshot(self.machine, 'msi', 'install')['mode'], 'central')
        grant.status = SoftwarePublisherGrant.STATUS_REVOKED
        grant.save(update_fields=['status'])
        self.assertEqual(endpoint_policy_sync_status(self.machine)['state'], 'pending')
        with self.assertRaisesRegex(PublisherPolicyError, 'publisher_policy_not_current'):
            operation_policy_snapshot(self.machine, 'msi', 'install')

    def test_older_heartbeat_without_policy_report_keeps_legacy_until_central_scope_is_assigned(self):
        now = timezone.now()
        self.machine.agent_version = 'legacy-agent-without-policy-field'
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['agent_version', 'status'])
        InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, received_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent_version': self.machine.agent_version, 'agent': {'capabilities': []}})

        self.assertEqual(endpoint_policy_sync_status(self.machine)['state'], 'not_managed')
        self.assertEqual(operation_policy_snapshot(self.machine, 'msi', 'install'), {'mode': 'legacy'})

        SoftwarePublisherGrant.objects.create(
            publisher=SoftwarePublisherRecord.objects.create(
                friendly_name='Central publisher', certificate_pem='public-only',
                fingerprint_sha256='f' * 64, subject='CN=Central', issuer='CN=CA', serial_number='04',
                not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
                status=SoftwarePublisherRecord.STATUS_APPROVED),
            scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        with self.assertRaisesRegex(PublisherPolicyError, 'publisher_policy_not_current'):
            operation_policy_snapshot(self.machine, 'msi', 'install')

    def test_revoked_central_scope_never_restores_legacy_pin_fallback_before_first_sync(self):
        now = timezone.now()
        SoftwarePublisherGrant.objects.create(
            publisher=SoftwarePublisherRecord.objects.create(
                friendly_name='Revoked central publisher', certificate_pem='public-only-test-data',
                fingerprint_sha256='d' * 64, subject='CN=Test', issuer='CN=Test CA', serial_number='02',
                not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
                status=SoftwarePublisherRecord.STATUS_REVOKED),
            scope=SoftwarePublisherGrant.SCOPE_GLOBAL, operation_scopes=['msi:install'],
            status=SoftwarePublisherGrant.STATUS_REVOKED)
        with self.assertRaisesRegex(PublisherPolicyError, 'publisher_policy_not_current'):
            operation_policy_snapshot(self.machine, 'msi', 'install')

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True,
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALIDITY_HOURS=24,
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEWAL_HOURS=6)
    def test_reconciliation_renews_six_hours_after_issue_not_six_hours_before_expiry(self):
        from unittest.mock import patch
        now = timezone.now()
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['status'])
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Renewal signer', certificate_pem='public-only', fingerprint_sha256='e' * 64,
            subject='CN=Renewal', issuer='CN=Renewal CA', serial_number='03',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        SoftwarePublisherGrant.objects.create(
            publisher=publisher, scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        issued = now - timedelta(hours=5, minutes=59)
        revision = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=1,
            envelope={'payload': {'publishers': [{'certificate_sha256': 'e' * 64,
                                                   'operations': ['msi:install']}]}},
            policy_sha256='f' * 64, signature_b64='signature', signing_key_id='test',
            issued_at=issued, expires_at=issued + timedelta(hours=24),
            status=SoftwarePublisherPolicyRevision.STATUS_APPLIED, applied_sha256='f' * 64)

        with patch('agents.internal_jobs.internal_capability', return_value=True), \
                patch('agents.software_publisher_policy.create_policy_sync_job', return_value=revision) as create:
            early = reconcile_publisher_policy_sync(limit=1, now=now)
            self.assertEqual(early['queued'], 0)
            create.assert_not_called()
            renewal_time = issued + timedelta(hours=6)
            due = reconcile_publisher_policy_sync(limit=1, now=renewal_time)
        self.assertEqual(due['queued'], 1)
        create.assert_called_once_with(self.machine.pk, reason='scheduled_policy_reconciliation', force=False)

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True)
    def test_dry_run_reports_candidates_without_advancing_cursor_or_creating_jobs(self):
        from unittest.mock import patch
        now = timezone.now()
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.save(update_fields=['status'])
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Dry-run signer', certificate_pem='public-only', fingerprint_sha256='9' * 64,
            subject='CN=Dry-run', issuer='CN=Dry-run CA', serial_number='06',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        SoftwarePublisherGrant.objects.create(publisher=publisher, scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        with patch('agents.internal_jobs.internal_capability', return_value=True), \
                patch('agents.software_publisher_policy.create_policy_sync_job') as create:
            result = reconcile_publisher_policy_sync(limit=1, now=now, dry_run=True)
        self.assertEqual(result['queued'], 1)
        self.assertTrue(result['dry_run'])
        create.assert_not_called()
        self.assertFalse(SoftwarePublisherPolicyReconciliationState.objects.exists())
        self.assertFalse(SoftwarePublisherPolicyRevision.objects.exists())
        self.assertFalse(AgentJob.objects.filter(job_type=AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY).exists())

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True,
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='publisher-supersession-test')
    def test_superseding_sync_cancels_old_job_and_revision(self):
        from unittest.mock import patch
        from .software_publisher_policy import create_policy_sync_job
        with patch('agents.internal_jobs.internal_capability', return_value=True), \
                override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=self.private_pem):
            initial = create_policy_sync_job(self.machine.pk, reason='supersession-test')
            replacement = create_policy_sync_job(self.machine.pk, reason='supersession-test', force=True)
        initial.refresh_from_db()
        initial.job.refresh_from_db()
        self.assertEqual(initial.status, SoftwarePublisherPolicyRevision.STATUS_CANCELLED)
        self.assertEqual(initial.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(replacement.sequence, initial.sequence + 1)

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True)
    def test_round_robin_reaches_endpoint_after_one_thousand_blocked_endpoints(self):
        from unittest.mock import patch
        now = timezone.now()
        global_publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Fairness signer', certificate_pem='public-only', fingerprint_sha256='a' * 64,
            subject='CN=Fairness', issuer='CN=Fairness CA', serial_number='04',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        SoftwarePublisherGrant.objects.create(
            publisher=global_publisher, scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)

        highest = max(AgentMachine.objects.values_list('pk', flat=True))
        previous = highest.int
        ordered_ids = [uuid.UUID(int=previous + index + 1) for index in range(1001)]
        endpoints = []
        self.machine.status = AgentMachine.STATUS_OFFLINE
        self.machine.save(update_fields=['status'])
        for index, endpoint_id in enumerate(ordered_ids):
            machine_id = f'fairness-{index:04d}'
            endpoints.append(AgentMachine(
                id=endpoint_id, machine_id=machine_id, hostname=f'FAIRNESS-{index:04d}',
                agent_token_hash=f'{index + 10000:064x}',
                status=AgentMachine.STATUS_ONLINE if index == 1000 else AgentMachine.STATUS_OFFLINE,
            ))
        AgentMachine.objects.bulk_create(endpoints)
        expected = ordered_ids[-1]

        def queue(endpoint_id, **kwargs):
            self.assertEqual(endpoint_id, expected)
            return object()

        with patch('agents.internal_jobs.internal_capability', return_value=True), \
                patch('agents.software_publisher_policy.create_policy_sync_job', side_effect=queue) as create:
            rounds = [reconcile_publisher_policy_sync(limit=200, now=now) for _ in range(6)]
        self.assertEqual([item['examined'] for item in rounds], [200, 200, 200, 200, 200, 2])
        self.assertEqual([item['queued'] for item in rounds], [0, 0, 0, 0, 0, 1])
        self.assertTrue(all(item['examined'] <= 200 for item in rounds))
        create.assert_called_once()
        self.assertEqual(SoftwarePublisherPolicyReconciliationState.objects.get(key='fleet').last_endpoint_uuid,
                         None)

    def test_invalid_agent_policy_state_is_not_current_even_when_revision_metadata_matches(self):
        now = timezone.now()
        self.machine.agent_version = 'policy-agent-1'
        self.machine.save(update_fields=['agent_version'])
        revision = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=4,
            envelope={'payload': {'publishers': []}}, policy_sha256='c' * 64,
            signature_b64='signature', signing_key_id='test', issued_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=23), status=SoftwarePublisherPolicyRevision.STATUS_APPLIED,
            applied_sha256='c' * 64)
        heartbeat = InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, received_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent_version': self.machine.agent_version,
                         'agent': {'capabilities': ['software_publisher_policy_sync:1'],
                                   'software_publisher_policy': {'state': 'invalid',
                                       'endpoint_uuid': str(self.machine.pk), 'sequence': 4,
                                       'policy_sha256': revision.policy_sha256,
                                       'expires_at': revision.expires_at.isoformat()}}})
        self.assertEqual(endpoint_policy_sync_status(self.machine, heartbeat=heartbeat, now=now)['state'], 'invalid')

    def test_authenticated_heartbeat_reconciles_lost_ack_for_exact_revision(self):
        now = timezone.now()
        self.machine.agent_version = 'policy-agent-2'
        self.machine.save(update_fields=['agent_version'])
        job = AgentJob.objects.create(endpoint=self.machine,
            job_type=AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY,
            payload={'schema_version': 1}, timeout_seconds=180, created_by='test', status=AgentJob.STATUS_SENT)
        revision = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=7,
            envelope={'payload': {'publishers': []}}, policy_sha256='d' * 64,
            signature_b64='signature', signing_key_id='test', issued_at=now - timedelta(hours=1),
            expires_at=now + timedelta(hours=23), status=SoftwarePublisherPolicyRevision.STATUS_SENT, job=job)
        snapshot = InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, received_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent_version': self.machine.agent_version,
                         'agent': {'capabilities': ['software_publisher_policy_sync:1'],
                                   'software_publisher_policy': {'state': 'current',
                                       'endpoint_uuid': str(self.machine.pk), 'sequence': revision.sequence,
                                       'policy_sha256': revision.policy_sha256,
                                       'expires_at': revision.expires_at.isoformat()}}})
        self.assertTrue(reconcile_policy_sync_heartbeat(self.machine.pk, snapshot.pk))
        revision.refresh_from_db()
        job.refresh_from_db()
        self.assertEqual(revision.status, SoftwarePublisherPolicyRevision.STATUS_APPLIED)
        self.assertEqual(revision.applied_sha256, revision.policy_sha256)
        self.assertEqual(job.status, AgentJob.STATUS_COMPLETED)
        self.assertTrue(job.result['reconciled_from_heartbeat'])

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True)
    def test_terminal_job_states_reconcile_revision_after_cancel_timeout_and_expiry(self):
        now = timezone.now()
        for index, job_status, expected in (
            (1, AgentJob.STATUS_CANCELLED, SoftwarePublisherPolicyRevision.STATUS_CANCELLED),
            (2, AgentJob.STATUS_TIMED_OUT, SoftwarePublisherPolicyRevision.STATUS_EXPIRED),
            (3, AgentJob.STATUS_EXPIRED, SoftwarePublisherPolicyRevision.STATUS_EXPIRED),
        ):
            job = AgentJob.objects.create(endpoint=self.machine,
                job_type=AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY, payload={'schema_version': 1},
                timeout_seconds=180, created_by='test', status=job_status)
            SoftwarePublisherPolicyRevision.objects.create(
                endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
                machine_id_snapshot=self.machine.machine_id, sequence=index,
                envelope={'payload': {'publishers': []}}, policy_sha256=f'{index:064x}',
                signature_b64='signature', signing_key_id='test', issued_at=now - timedelta(hours=1),
                expires_at=now + timedelta(hours=23), status=SoftwarePublisherPolicyRevision.STATUS_QUEUED,
                job=job)
        rounds = [reconcile_publisher_policy_sync(limit=1, now=now) for _ in range(3)]
        statuses = dict(SoftwarePublisherPolicyRevision.objects.order_by('sequence').values_list('sequence', 'status'))
        self.assertEqual(statuses, {1: 'cancelled', 2: 'expired', 3: 'expired'})
        self.assertEqual([round_result['terminal_reconciled'] for round_result in rounds], [1, 1, 1])

    def test_unchanged_publisher_pins_remain_authorized_across_policy_renewal(self):
        now = timezone.now()
        self.machine.agent_version = 'policy-agent-3'
        self.machine.save(update_fields=['agent_version'])
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Renewal pin', certificate_pem='public-only', fingerprint_sha256='b' * 64,
            subject='CN=Renewal pin', issuer='CN=Renewal CA', serial_number='05',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        SoftwarePublisherGrant.objects.create(publisher=publisher, scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        old = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=1,
            envelope={'payload': {'publishers': [{'certificate_sha256': 'b' * 64,
                                                   'operations': ['msi:install']}]}},
            policy_sha256='1' * 64, signature_b64='signature', signing_key_id='test',
            issued_at=now - timedelta(hours=7), expires_at=now + timedelta(hours=17),
            status=SoftwarePublisherPolicyRevision.STATUS_APPLIED, applied_sha256='1' * 64)
        newer = SoftwarePublisherPolicyRevision.objects.create(
            endpoint=self.machine, endpoint_uuid_snapshot=self.machine.pk,
            machine_id_snapshot=self.machine.machine_id, sequence=2,
            envelope=old.envelope, policy_sha256='2' * 64, signature_b64='signature', signing_key_id='test',
            issued_at=now, expires_at=now + timedelta(hours=24), status=SoftwarePublisherPolicyRevision.STATUS_QUEUED)
        heartbeat = InventorySnapshot.objects.create(machine=self.machine, collected_at=now, received_at=now,
            hostname=self.machine.hostname, raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': self.machine.machine_id, 'agent_version': self.machine.agent_version,
                'agent': {'capabilities': ['software_publisher_policy_sync:1'],
                    'software_publisher_policy': {'state': 'current', 'endpoint_uuid': str(self.machine.pk),
                        'sequence': 1, 'policy_sha256': old.policy_sha256,
                        'expires_at': old.expires_at.isoformat()}}})
        snapshot = {'mode': 'central', 'sequence': 1, 'policy_sha256': old.policy_sha256,
                    'publisher_sha256': ['b' * 64]}
        self.assertEqual(endpoint_policy_sync_status(self.machine, now=now, heartbeat=heartbeat)['state'], 'current')
        self.assertTrue(operation_policy_snapshot_still_authorized(self.machine, snapshot, 'msi', 'install'))
        self.assertEqual(newer.status, SoftwarePublisherPolicyRevision.STATUS_QUEUED)
        grant = SoftwarePublisherGrant.objects.get(publisher=publisher)
        grant.status = SoftwarePublisherGrant.STATUS_REVOKED
        grant.save(update_fields=['status'])
        self.assertFalse(operation_policy_snapshot_still_authorized(self.machine, snapshot, 'msi', 'install'))

    def test_offline_campaign_binds_first_central_policy_without_reconfirmation(self):
        now = timezone.now()
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Offline campaign publisher', certificate_pem='public-only',
            fingerprint_sha256='c' * 64, subject='CN=Offline', issuer='CN=CA', serial_number='07',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        grant = SoftwarePublisherGrant.objects.create(
            publisher=publisher, scope=SoftwarePublisherGrant.SCOPE_ENDPOINT,
            endpoint_uuid_snapshot=str(self.machine.pk), machine_id_snapshot=self.machine.machine_id,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        self.machine.status = AgentMachine.STATUS_OFFLINE
        self.machine.last_seen_at = None
        self.machine.save(update_fields=['status', 'last_seen_at'])

        frozen = campaign_operation_policy_snapshot(self.machine, 'msi', 'install')
        self.assertEqual(frozen, {'mode': 'central_pending', 'publisher_sha256': ['c' * 64]})
        self.assertTrue(operation_policy_snapshot_still_authorized(self.machine, frozen, 'msi', 'install'))
        grant.status = SoftwarePublisherGrant.STATUS_REVOKED
        grant.save(update_fields=['status'])
        self.assertFalse(operation_policy_snapshot_still_authorized(self.machine, frozen, 'msi', 'install'))


class PublisherCertificateTests(TestCase):
    def test_certificate_metadata_requires_code_signing_ekus(self):
        from cryptography import x509
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        from .software_publisher_policy import certificate_from_bytes, PublisherPolicyError
        from datetime import datetime, timezone as dt_timezone

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Synthetic Code Publisher')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(1234).not_valid_before(datetime.now(dt_timezone.utc) - timedelta(days=1))
                .not_valid_after(datetime.now(dt_timezone.utc) + timedelta(days=30))
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
                .sign(key, hashes.SHA256()))
        der = cert.public_bytes(serialization.Encoding.DER)
        parsed, metadata = certificate_from_bytes(der)
        self.assertEqual(metadata['fingerprint_sha256'], parsed.fingerprint(hashes.SHA256()).hex())
        self.assertEqual(metadata['serial_number'], '4d2')
        with self.assertRaises(PublisherPolicyError):
            certificate_from_bytes(b'not a certificate')
        ec_key = ec.generate_private_key(ec.SECP256R1())
        ec_cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(ec_key.public_key())
                   .serial_number(1235).not_valid_before(datetime.now(dt_timezone.utc) - timedelta(days=1))
                   .not_valid_after(datetime.now(dt_timezone.utc) + timedelta(days=30))
                   .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
                   .sign(ec_key, hashes.SHA256()))
        _parsed_ec_cert, ec_metadata = certificate_from_bytes(ec_cert.public_bytes(serialization.Encoding.DER))
        self.assertEqual(len(ec_metadata['fingerprint_sha256']), 64)

    def test_pe_certificate_table_returns_candidate_without_claiming_authenticode_validation(self):
        from cryptography import x509
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import rsa
        from datetime import datetime, timezone as dt_timezone
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from .software_package_storage import extract_authenticode_signer_candidates

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Synthetic PE Publisher')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(77).not_valid_before(datetime.now(dt_timezone.utc) - timedelta(days=1))
                .not_valid_after(datetime.now(dt_timezone.utc) + timedelta(days=30))
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
                .sign(key, hashes.SHA256()))
        pkcs7_der = (pkcs7.PKCS7SignatureBuilder().set_data(b'synthetic signer data')
                     .add_signer(cert, key, hashes.SHA256()).sign(serialization.Encoding.DER,
                        [pkcs7.PKCS7Options.DetachedSignature]))
        record = (8 + len(pkcs7_der)).to_bytes(4, 'little') + (0x0200).to_bytes(2, 'little') + (2).to_bytes(2, 'little') + pkcs7_der
        record += b'\0' * ((-len(record)) % 8)
        pe_offset = 64
        optional_size = 240
        optional = bytearray(optional_size)
        optional[:2] = (0x20b).to_bytes(2, 'little')
        cert_offset = pe_offset + 24 + optional_size
        optional[112 + 4 * 8:112 + 4 * 8 + 4] = cert_offset.to_bytes(4, 'little')
        optional[112 + 4 * 8 + 4:112 + 4 * 8 + 8] = len(record).to_bytes(4, 'little')
        dos = bytearray(64); dos[:2] = b'MZ'; dos[0x3c:0x40] = pe_offset.to_bytes(4, 'little')
        coff = bytearray(20); coff[:2] = (0x8664).to_bytes(2, 'little'); coff[2:4] = (1).to_bytes(2, 'little')
        coff[16:18] = optional_size.to_bytes(2, 'little'); coff[18:20] = (0x0002).to_bytes(2, 'little')
        pe = bytes(dos) + b'PE\0\0' + bytes(coff) + bytes(optional) + record
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'synthetic.exe'
            path.write_bytes(pe)
            candidates = extract_authenticode_signer_candidates(path)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]['fingerprint_sha256'], cert.fingerprint(hashes.SHA256()).hex())
        self.assertEqual(candidates[0]['extraction'], 'pe_certificate_table_candidate_not_verified')


class PublisherManagementApiTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser('publisher-admin')
        self.machine, self.agent_token = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PUBLISHER-API', machine_id=str(uuid.uuid4()))
        self.client = Client()
        self.client.force_login(self.admin)

    @staticmethod
    def certificate_bytes():
        from cryptography import x509
        from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
        from datetime import datetime, timezone as dt_timezone
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Synthetic API Publisher')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(987).not_valid_before(datetime.now(dt_timezone.utc) - timedelta(days=1))
                .not_valid_after(datetime.now(dt_timezone.utc) + timedelta(days=30))
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING]), critical=False)
                .sign(key, hashes.SHA256()))
        return cert.public_bytes(serialization.Encoding.DER)

    def test_certificate_upload_stays_draft_and_csrf_is_enforced(self):
        response = self.client.post(reverse('software-publisher-create'), {
            'friendly_name': 'Synthetic publisher', 'reason': 'Review request',
            'certificate': SimpleUploadedFile('publisher.cer', self.certificate_bytes()),
        })
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['item']['status'], SoftwarePublisherRecord.STATUS_DRAFT)
        self.assertEqual(response.json()['item']['fingerprint_sha256'].__len__(), 64)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.admin)
        denied = csrf_client.post(reverse('software-publisher-revoke', args=[response.json()['item']['id']]),
                                  data='{"reason":"no token"}', content_type='application/json')
        self.assertEqual(denied.status_code, 403)

    def test_replacement_registration_is_linked_audited_and_stays_unapproved(self):
        from .software_publisher_policy import certificate_from_bytes
        _old_certificate, old_metadata = certificate_from_bytes(self.certificate_bytes())
        previous = SoftwarePublisherRecord.objects.create(
            friendly_name='Previous signer', created_by=self.admin, reason='Current production signer',
            **old_metadata)
        response = self.client.post(reverse('software-publisher-create'), {
            'friendly_name': 'Renewed signer', 'reason': 'Certificate renewal',
            'replaces_id': str(previous.pk),
            'certificate': SimpleUploadedFile('renewed.cer', self.certificate_bytes()),
        })
        self.assertEqual(response.status_code, 201, response.content)
        renewed = SoftwarePublisherRecord.objects.get(pk=response.json()['item']['id'])
        self.assertEqual(renewed.replaces_id, previous.pk)
        self.assertEqual(renewed.status, SoftwarePublisherRecord.STATUS_DRAFT)
        self.assertTrue(AuditEvent.objects.filter(
            event_type='software_publisher.created', actor_name=self.admin.get_username(),
            metadata__replaces_id=str(previous.pk)).exists())

    def test_endpoint_grant_uses_uuid_and_machine_id_and_duplicate_identity_is_rejected(self):
        now = timezone.now()
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Synthetic API publisher', certificate_pem='public cert',
            fingerprint_sha256='c' * 64, subject='CN=Synthetic', issuer='CN=CA', serial_number='01',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        url = reverse('software-publisher-grant-create', args=[publisher.pk])
        allowed = self.client.post(url, data=json.dumps({
            'scope': 'endpoint', 'endpoint_ids': [str(self.machine.pk)],
            'operation_scopes': ['msi:install'], 'reason': 'Pilot scope',
        }), content_type='application/json')
        self.assertEqual(allowed.status_code, 201, allowed.content)
        grant = SoftwarePublisherGrant.objects.get(pk=allowed.json()['items'][0]['id'])
        self.assertEqual(grant.endpoint_uuid_snapshot, self.machine.pk)
        self.assertEqual(grant.machine_id_snapshot, self.machine.machine_id)
        self.assertEqual(grant.status, SoftwarePublisherGrant.STATUS_DRAFT)

        duplicate, _ = AgentMachine.create_with_token(hostname='SYNTHETIC-PUBLISHER-DUP', machine_id=self.machine.machine_id)
        rejected = self.client.post(url, data=json.dumps({
            'scope': 'endpoint', 'endpoint_ids': [str(duplicate.pk)],
            'operation_scopes': ['msi:install'], 'reason': 'Must reject duplicate machine identity',
        }), content_type='application/json')
        self.assertEqual(rejected.status_code, 400)

    def test_nontechnical_operator_cannot_view_publisher_records(self):
        # staff gets past the dashboard's staff-only route guard; it still has
        # no NightOwl publisher permission and must be denied by the API view.
        ordinary = get_user_model().objects.create_user('ordinary-publisher-viewer', is_staff=True)
        client = Client()
        client.force_login(ordinary)
        self.assertEqual(client.get(reverse('software-publishers-data')).status_code, 403)

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True,
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='publisher-api-test',
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM='')
    def test_sync_job_uses_independent_capability_and_remains_queued(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        self.machine.status = AgentMachine.STATUS_ONLINE
        self.machine.last_seen_at = timezone.now()
        self.machine.agent_version = 'test-agent'
        self.machine.save(update_fields=['status', 'last_seen_at', 'agent_version'])
        now = timezone.now()
        InventorySnapshot.objects.create(
            machine=self.machine, collected_at=now, hostname=self.machine.hostname,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.machine.machine_id,
                         'agent_version': self.machine.agent_version,
                         'agent': {'capabilities': ['software_publisher_policy_sync:1']}})
        with override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=pem), \
                __import__('unittest.mock', fromlist=['patch']).patch(
                    'agents.internal_jobs.internal_capability', return_value=True):
            response = self.client.post(
                reverse('software-publisher-sync-endpoint', args=[self.machine.pk]),
                data=json.dumps({'reason': 'Manual pilot sync'}), content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)
        revision = SoftwarePublisherPolicyRevision.objects.get(pk=response.json()['revision_id'])
        job = revision.job
        self.assertEqual(job.job_type, AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY)
        self.assertEqual(job.status, AgentJob.STATUS_QUEUED)

    @override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True,
                       NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='publisher-pull-revocation-test')
    def test_pull_revocation_cancels_job_and_revision_together(self):
        from unittest.mock import patch
        from .software_publisher_policy import create_policy_sync_job

        now = timezone.now()
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='Pull revocation signer', certificate_pem='public-only-test-data',
            fingerprint_sha256='8' * 64, subject='CN=Pull revoke', issuer='CN=Pull revoke CA', serial_number='08',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        grant = SoftwarePublisherGrant.objects.create(publisher=publisher,
            scope=SoftwarePublisherGrant.SCOPE_GLOBAL, operation_scopes=['msi:install'],
            status=SoftwarePublisherGrant.STATUS_APPROVED)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()).decode()
        with override_settings(NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=private_pem), \
                patch('agents.internal_jobs.internal_capability', return_value=True):
            revision = create_policy_sync_job(self.machine.pk, reason='pull-revocation-test')
            grant.status = SoftwarePublisherGrant.STATUS_REVOKED
            grant.save(update_fields=['status'])
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {self.agent_token}')
            response = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')

        revision.refresh_from_db()
        revision.job.refresh_from_db()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(str(revision.job.pk), [item.get('id') for item in response.json().get('jobs', [])])
        self.assertEqual(revision.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(revision.status, SoftwarePublisherPolicyRevision.STATUS_CANCELLED)
