import json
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
                     SoftwarePublisherRecord)
from .software_publisher_policy import (POLICY_PURPOSE, build_policy_payload,
    canonical_json, endpoint_policy_sync_status, operation_policy_snapshot,
    sign_policy_payload, verify_policy_signature, PublisherPolicyError)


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
        self.machine.save(update_fields=['agent_version'])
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
                         'agent': {'software_publisher_policy': {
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
        self.machine, _ = AgentMachine.create_with_token(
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
