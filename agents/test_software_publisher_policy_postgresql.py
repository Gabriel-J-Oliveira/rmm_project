import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .models import (AgentMachine, AgentJob, SoftwarePublisherGrant,
                     SoftwarePublisherPolicyRevision, SoftwarePublisherRecord)
from .software_publisher_policy import create_policy_sync_job, reconcile_publisher_policy_sync


class PublisherPolicyPostgreSQLConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_concurrent_reconciliation_materializes_one_revision_and_job(self):
        if connection.vendor != 'postgresql':
            self.skipTest('This concurrency contract requires PostgreSQL row-level locks.')
        machine, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PUBLISHER-LOCK', machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()

        def sync_once():
            close_old_connections()
            try:
                return create_policy_sync_job(machine.pk, reason='concurrency-test').pk
            finally:
                close_old_connections()

        with override_settings(
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True,
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='publisher-lock-test',
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=pem,
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALID_HOURS=24,
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEW_HOURS=6,
        ):
            # Keep one stable process-wide mock for both workers. Patching this
            # global independently inside each thread races on mock restoration,
            # allowing one worker to call the real capability check.
            with patch('agents.internal_jobs.internal_capability', return_value=True):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    first, second = list(pool.map(lambda _: sync_once(), range(2)))

        self.assertEqual(first, second)
        self.assertEqual(SoftwarePublisherPolicyRevision.objects.filter(endpoint_uuid_snapshot=machine.pk).count(), 1)
        self.assertEqual(AgentJob.objects.filter(endpoint=machine,
            job_type=AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY,
            status=AgentJob.STATUS_QUEUED).count(), 1)

    def test_concurrent_fleet_rounds_serialize_the_persistent_cursor(self):
        if connection.vendor != 'postgresql':
            self.skipTest('This concurrency contract requires PostgreSQL row-level locks.')
        machine, _ = AgentMachine.create_with_token(
            hostname='SYNTHETIC-PUBLISHER-CURSOR-LOCK', machine_id=str(uuid.uuid4()), status=AgentMachine.STATUS_ONLINE)
        now = timezone.now()
        publisher = SoftwarePublisherRecord.objects.create(
            friendly_name='PostgreSQL cursor signer', certificate_pem='public-only-test-data',
            fingerprint_sha256='a' * 64, subject='CN=Cursor', issuer='CN=Cursor CA', serial_number='07',
            not_before=now - timedelta(days=1), not_after=now + timedelta(days=30),
            status=SoftwarePublisherRecord.STATUS_APPROVED)
        SoftwarePublisherGrant.objects.create(publisher=publisher, scope=SoftwarePublisherGrant.SCOPE_GLOBAL,
            operation_scopes=['msi:install'], status=SoftwarePublisherGrant.STATUS_APPROVED)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()

        def sync_once():
            close_old_connections()
            try:
                return reconcile_publisher_policy_sync(limit=1)
            finally:
                close_old_connections()

        with override_settings(
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SYNC_ENABLED=True,
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_SIGNING_KEY_ID='publisher-cursor-lock-test',
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_PRIVATE_KEY_PEM=pem,
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_VALIDITY_HOURS=24,
            NIGHTOWL_SOFTWARE_PUBLISHER_POLICY_RENEWAL_HOURS=6,
        ):
            with patch('agents.internal_jobs.internal_capability', return_value=True):
                with ThreadPoolExecutor(max_workers=2) as pool:
                    results = list(pool.map(lambda _: sync_once(), range(2)))

        self.assertEqual(sum(result['queued'] for result in results), 1)
        self.assertEqual(SoftwarePublisherPolicyRevision.objects.filter(
            endpoint_uuid_snapshot=machine.pk).count(), 1)
        self.assertEqual(AgentJob.objects.filter(endpoint=machine,
            job_type=AgentJob.TYPE_SYNC_SOFTWARE_PUBLISHER_POLICY,
            status=AgentJob.STATUS_QUEUED).count(), 1)
