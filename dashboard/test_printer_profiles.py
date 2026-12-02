import uuid
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import connection, close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from agents.models import AgentJob, AuditEvent, PrinterProfile, PrinterProfileRevision, SoftwarePackageRecord
from agents.printer_profiles import (
    PrinterProfileError, approved_printer_profile_snapshot, approve_printer_profile_revision, create_printer_profile_revision,
    normalize_printer_configuration, revoke_printer_profile_revision,
)


def configuration(connection_type='shared_unc', strategy=None, **overrides):
    if connection_type == 'shared_unc':
        connection = {'type': 'shared_unc', 'scope': 'machine', 'path': r'\\print01.example.test\Finance'}
    else:
        connection = {'type': 'tcp_ip', 'scope': 'user', 'address': '192.0.2.45',
                      'queue_name': 'Finance TCP', 'protocol': 'raw', 'protocol_parameters': {'port': 9100}}
    if strategy is None:
        strategy = 'server_managed' if connection_type == 'shared_unc' else 'preinstalled'
    driver = {'strategy': strategy, 'name': 'Contoso Universal' if strategy == 'preinstalled' else '',
              'architecture': 'x64' if strategy == 'preinstalled' else ''}
    driver.update(overrides)
    return {'schema_version': 2, 'connection': connection, 'driver': driver}


class PrinterProfileServiceTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_superuser('printer-admin')

    def test_normalizes_unc_and_validates_machine_or_user_scope(self):
        normalized, package = normalize_printer_configuration(configuration())
        self.assertIsNone(package)
        self.assertEqual(normalized['connection']['path'], r'\\print01.example.test\Finance')
        self.assertEqual(normalized['connection']['scope'], 'machine')

    def test_normalizes_tcp_ipv4_dns_and_ipv6_and_port(self):
        for address, expected in [('192.0.2.45', '192.0.2.45'), ('PRINTER.Example.Test.', 'printer.example.test'),
                                  ('[2001:db8::4]', '2001:db8::4')]:
            value = configuration('tcp_ip')
            value['connection']['address'] = address
            normalized, _ = normalize_printer_configuration(value)
            self.assertEqual(normalized['connection']['address'], expected)
            self.assertEqual(normalized['connection']['queue_name'], 'Finance TCP')
            self.assertEqual(normalized['connection']['protocol'], 'raw')
            self.assertEqual(normalized['connection']['protocol_parameters'], {'port': 9100})
            self.assertEqual(normalized['schema_version'], 2)
        value = configuration('tcp_ip')
        value['connection']['protocol_parameters']['port'] = 65536
        with self.assertRaises(PrinterProfileError) as error:
            normalize_printer_configuration(value)
        self.assertEqual(error.exception.code, 'tcp_port_invalid')

    def test_lpr_requires_explicit_remote_queue_and_typed_byte_counting(self):
        value = configuration('tcp_ip')
        value['connection']['protocol'] = 'lpr'
        value['connection']['protocol_parameters'] = {
            'port': 515, 'remote_queue_name': 'FollowMe-Test', 'byte_counting': True,
        }
        normalized, _ = normalize_printer_configuration(value)
        self.assertEqual(normalized['connection']['protocol_parameters']['remote_queue_name'], 'FollowMe-Test')
        self.assertTrue(normalized['connection']['protocol_parameters']['byte_counting'])
        value['connection']['protocol_parameters']['byte_counting'] = 'true'
        with self.assertRaises(PrinterProfileError) as error:
            normalize_printer_configuration(value)
        self.assertEqual(error.exception.code, 'lpr_byte_counting_invalid')

    def test_legacy_tcp_configuration_requires_explicit_protocol_and_queue_fields(self):
        value = configuration('tcp_ip')
        value['schema_version'] = 1
        value['connection'] = {'type': 'tcp_ip', 'scope': 'user', 'address': '192.0.2.45', 'port': 9100}
        with self.assertRaises(PrinterProfileError) as error:
            normalize_printer_configuration(value)
        self.assertEqual(error.exception.code, 'tcp_profile_contract_incomplete')

    def test_unc_blocks_traversal_and_non_unc_managed_server_strategy(self):
        value = configuration()
        value['connection']['path'] = r'\\print01\..\Admin'
        with self.assertRaises(PrinterProfileError):
            normalize_printer_configuration(value)
        value = configuration('tcp_ip', strategy='server_managed')
        with self.assertRaises(PrinterProfileError) as error:
            normalize_printer_configuration(value)
        self.assertEqual(error.exception.code, 'server_managed_requires_unc')

    def test_driver_strategies_and_inf_cat_references_are_declarative_only(self):
        value = configuration(strategy='preinstalled', name='Contoso Universal')
        value['driver'].update({'architecture': 'x64', 'reference_format': 'inf', 'reference_name': 'contoso.inf'})
        normalized, _ = normalize_printer_configuration(value)
        self.assertEqual(normalized['driver']['reference_status'], 'reference_only')
        self.assertEqual(normalized['driver']['reference_name'], 'contoso.inf')
        self.assertEqual(normalized['driver']['architecture'], 'x64')
        self.assertEqual(normalized['driver']['architecture_compatibility'], 'not_verified')
        self.assertNotIn('install', normalized)
        value['driver']['reference_format'] = 'exe'
        with self.assertRaises(PrinterProfileError):
            normalize_printer_configuration(value)

    def test_executable_driver_strategies_reject_unknown_or_missing_architecture(self):
        for strategy in ('preinstalled', 'approved_package'):
            value = configuration('tcp_ip', strategy=strategy, name='Driver', architecture='unknown')
            with self.assertRaises(PrinterProfileError) as error:
                normalize_printer_configuration(value)
            self.assertEqual(error.exception.code, 'driver_architecture_required')

    def test_approved_driver_package_is_snapshotted_without_duplicating_artifact_or_trust(self):
        package = SoftwarePackageRecord.objects.create(
            friendly_name='Approved driver bundle', package_type=SoftwarePackageRecord.TYPE_MSI,
            approval_status=SoftwarePackageRecord.STATUS_APPROVED, artifact_key='private/driver.bin',
            sha256='a' * 64, size_bytes=4096, artifact_revision=3, revision=5,
            signature_status=SoftwarePackageRecord.SIGNATURE_UNKNOWN,
        )
        value = configuration(strategy='approved_package', name='Contoso PCL', architecture='x64',
                              package_id=str(package.pk))
        normalized, linked = normalize_printer_configuration(value)
        self.assertEqual(linked.pk, package.pk)
        snapshot = normalized['driver']['package']
        self.assertEqual(snapshot['sha256'], 'a' * 64)
        self.assertEqual(snapshot['artifact_revision'], 3)
        self.assertTrue(snapshot['publisher_trust_is_separate'])

        profile, _ = create_printer_profile_revision(self.actor, friendly_name='Driver printer', description='',
            reason='Link approved package', configuration=value)
        approve_printer_profile_revision(self.actor, profile.pk, 1, 'Profile reviewed')
        self.assertEqual(approved_printer_profile_snapshot(profile.pk, 1)['configuration_sha256'],
                         profile.revisions.get(revision=1).configuration_sha256)
        package.approval_status = SoftwarePackageRecord.STATUS_REVOKED
        package.save(update_fields=['approval_status'])
        with self.assertRaises(PrinterProfileError) as error:
            approved_printer_profile_snapshot(profile.pk, 1)
        self.assertEqual(error.exception.code, 'driver_package_snapshot_stale')

    def test_approval_rejects_driver_package_changed_since_profile_revision(self):
        package = SoftwarePackageRecord.objects.create(
            friendly_name='Driver bundle', package_type=SoftwarePackageRecord.TYPE_EXE,
            approval_status=SoftwarePackageRecord.STATUS_APPROVED, artifact_key='private/driver.exe',
            sha256='c' * 64, size_bytes=4096,
        )
        value = configuration(strategy='approved_package', name='Vendor Driver', architecture='x64', package_id=str(package.pk))
        profile, _ = create_printer_profile_revision(self.actor, friendly_name='Printer', description='',
            reason='Bind approved driver package', configuration=value)
        package.approval_status = SoftwarePackageRecord.STATUS_REVOKED
        package.save(update_fields=['approval_status'])
        with self.assertRaises(PrinterProfileError) as error:
            approve_printer_profile_revision(self.actor, profile.pk, 1, 'Attempt approval')
        self.assertEqual(error.exception.code, 'driver_package_snapshot_stale')

    def test_create_edit_approval_revocation_and_history_are_audited(self):
        profile, revision1 = create_printer_profile_revision(
            self.actor, friendly_name='Finance printer', description='Floor 2', reason='Initial survey', configuration=configuration())
        self.assertEqual(profile.status, PrinterProfile.STATUS_DRAFT)
        self.assertEqual(revision1.revision, 1)
        approved_profile, approved = approve_printer_profile_revision(self.actor, profile.pk, 1, 'Reviewed request CHG-18')
        self.assertEqual(approved_profile.status, PrinterProfile.STATUS_APPROVED)
        self.assertEqual(approved.approved_by_snapshot, self.actor.get_username())

        edited_profile, revision2 = create_printer_profile_revision(
            self.actor, friendly_name='Finance printer', description='Moved floor', reason='Approved relocation',
            configuration=configuration('tcp_ip'), profile_id=profile.pk, expected_revision=1)
        revision1.refresh_from_db()
        self.assertEqual(revision1.status, PrinterProfileRevision.STATUS_SUPERSEDED)
        self.assertEqual(revision1.description, 'Floor 2')
        self.assertEqual(revision2.status, PrinterProfileRevision.STATUS_DRAFT)
        self.assertEqual(edited_profile.current_revision, 2)
        approve_printer_profile_revision(self.actor, edited_profile.pk, 2, 'Revisão de configuração conferida')
        revoke_printer_profile_revision(self.actor, edited_profile.pk, 2, 'Cancel pending rollout')
        revision2.refresh_from_db()
        self.assertEqual(revision2.status, PrinterProfileRevision.STATUS_REVOKED)
        self.assertEqual(AuditEvent.objects.filter(event_type__startswith='printer_profile.').count(), 5)

    def test_new_revision_after_revocation_preserves_revoked_revision_and_history(self):
        profile, first = create_printer_profile_revision(
            self.actor, friendly_name='FollowMe', description='', reason='Initial', configuration=configuration())
        approve_printer_profile_revision(self.actor, profile.pk, 1, 'Approved')
        revoke_printer_profile_revision(self.actor, profile.pk, 1, 'Certificate policy changed')
        profile, second = create_printer_profile_revision(
            self.actor, friendly_name='FollowMe', description='Updated port', reason='New reviewed configuration',
            configuration=configuration('tcp_ip'), profile_id=profile.pk, expected_revision=1)
        first.refresh_from_db()
        self.assertEqual(first.status, PrinterProfileRevision.STATUS_REVOKED)
        self.assertEqual(first.revocation_reason, 'Certificate policy changed')
        self.assertIsNotNone(first.revoked_at)
        self.assertEqual(second.revision, 2)
        self.assertEqual(second.status, PrinterProfileRevision.STATUS_DRAFT)
        self.assertEqual(profile.status, PrinterProfile.STATUS_DRAFT)
        self.assertEqual(profile.revisions.count(), 2)

    def test_stale_edit_and_empty_approval_or_revocation_reason_are_rejected(self):
        profile, _ = create_printer_profile_revision(self.actor, friendly_name='A', description='', reason='Initial', configuration=configuration())
        with self.assertRaises(PrinterProfileError) as error:
            create_printer_profile_revision(self.actor, friendly_name='B', description='', reason='Stale update', configuration=configuration(),
                                            profile_id=profile.pk, expected_revision=0)
        self.assertEqual(error.exception.code, 'stale_revision')
        with self.assertRaises(PrinterProfileError):
            approve_printer_profile_revision(self.actor, profile.pk, 1, '')

    def test_future_reference_resolves_only_current_approved_profile_revision(self):
        profile, _ = create_printer_profile_revision(self.actor, friendly_name='A', description='',
                                                      reason='Initial', configuration=configuration())
        with self.assertRaises(PrinterProfileError):
            approved_printer_profile_snapshot(profile.pk, 1)
        approve_printer_profile_revision(self.actor, profile.pk, 1, 'Approved for future policy reference')
        snapshot = approved_printer_profile_snapshot(profile.pk, 1)
        self.assertEqual(snapshot['profile_id'], str(profile.pk))
        self.assertEqual(snapshot['revision'], 1)
        self.assertEqual(len(snapshot['configuration_sha256']), 64)
        self.assertEqual(snapshot['configuration']['schema_version'], 2)
        with self.assertRaises(PrinterProfileError):
            approved_printer_profile_snapshot(profile.pk, True)

    def test_revision_content_and_governance_cannot_be_rewritten_or_deleted(self):
        profile, revision = create_printer_profile_revision(self.actor, friendly_name='A', description='', reason='Initial', configuration=configuration())
        revision.friendly_name = 'Tampered'
        with self.assertRaises(ValidationError):
            revision.save()
        with self.assertRaises(ValidationError):
            PrinterProfileRevision.objects.filter(pk=revision.pk).update(status=PrinterProfileRevision.STATUS_APPROVED)
        with self.assertRaises(ValidationError):
            revision.delete()

    def test_queryset_update_and_bulk_update_cannot_rewrite_history_or_governance(self):
        profile, revision = create_printer_profile_revision(
            self.actor, friendly_name='Immutable', description='', reason='Original reason', configuration=configuration())
        protected_updates = [
            {'change_reason': 'rewritten'}, {'friendly_name': 'rewritten'},
            {'configuration_sha256': '0' * 64}, {'created_by': self.actor}, {'approved_by': self.actor},
            {'status': PrinterProfileRevision.STATUS_APPROVED}, {'revocation_reason': 'rewritten'},
        ]
        for values in protected_updates:
            with self.subTest(values=tuple(values)):
                with self.assertRaises(ValidationError):
                    PrinterProfileRevision.objects.filter(pk=revision.pk).update(**values)
        revision.description = 'rewritten through bulk_update'
        with self.assertRaises(ValidationError):
            PrinterProfileRevision.objects.bulk_update([revision], ['description'])

    def test_user_fk_cleanup_preserves_immutable_operator_snapshot(self):
        profile, revision = create_printer_profile_revision(
            self.actor, friendly_name='Actor snapshot', description='', reason='Initial', configuration=configuration())
        actor_name = self.actor.get_username()
        self.actor.delete()
        revision.refresh_from_db()
        self.assertIsNone(revision.created_by_id)
        self.assertEqual(revision.created_by_snapshot, actor_name)

    def test_approved_snapshot_recomputes_digest_before_returning_configuration(self):
        profile, revision = create_printer_profile_revision(
            self.actor, friendly_name='Digest check', description='', reason='Create', configuration=configuration())
        approve_printer_profile_revision(self.actor, profile.pk, 1, 'Approve')
        with mock.patch('agents.printer_profiles._digest', return_value='0' * 64):
            with self.assertRaises(PrinterProfileError) as error:
                approved_printer_profile_snapshot(profile.pk, 1)
        self.assertEqual(error.exception.code, 'printer_profile_digest_mismatch')

    def test_audit_failure_rolls_back_profile_and_revision_changes(self):
        with mock.patch('agents.printer_profiles.create_audit_event', return_value=None):
            with self.assertRaises(PrinterProfileError) as error:
                create_printer_profile_revision(self.actor, friendly_name='No audit', description='',
                    reason='Must be recorded', configuration=configuration())
        self.assertEqual(error.exception.code, 'audit_persist_failed')
        self.assertFalse(PrinterProfile.objects.filter(friendly_name='No audit').exists())
        self.assertEqual(PrinterProfileRevision.objects.count(), 0)


class PrinterProfileApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('print-operator', is_staff=True)
        self.client = Client()
        self.client.force_login(self.user)

    def grant(self, codename):
        permission = Permission.objects.get(content_type__app_label='agents', codename=codename)
        self.user.user_permissions.add(permission)

    def test_read_edit_approve_revoke_permissions_are_separate_and_csrf_protected(self):
        view_url = reverse('printer-profiles')
        self.assertEqual(self.client.get(view_url).status_code, 403)
        self.grant('view_printerprofile')
        self.assertEqual(self.client.get(view_url).status_code, 200)
        create_url = reverse('printer-profile-create')
        payload = {'friendly_name': 'Queue', 'description': '', 'reason':'Initial queue registration', 'configuration': configuration()}
        self.assertEqual(self.client.post(create_url, data=payload, content_type='application/json').status_code, 403)
        self.grant('add_printerprofile')
        response = self.client.post(create_url, data=payload, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        profile_id = response.json()['item']['id']
        approve_url = reverse('printer-profile-approve', kwargs={'pk':profile_id, 'revision':1})
        self.assertEqual(self.client.post(approve_url, data={'reason':'checked'}, content_type='application/json').status_code, 403)
        self.grant('approve_printerprofile')
        self.assertEqual(self.client.post(approve_url, data={'reason':'checked'}, content_type='application/json').status_code, 200)
        revoke_url = reverse('printer-profile-revoke', kwargs={'pk':profile_id, 'revision':1})
        self.assertEqual(self.client.post(revoke_url, data={'reason':'withdraw'}, content_type='application/json').status_code, 403)
        self.grant('revoke_printerprofile')
        self.assertEqual(self.client.post(revoke_url, data={'reason':'withdraw'}, content_type='application/json').status_code, 200)

    def test_profile_page_integrates_separate_tab_and_no_operational_actions(self):
        self.grant('view_printerprofile')
        response = self.client.get(reverse('software-inventory'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-software-tab="printer-profiles"')
        self.assertContains(response, 'data-printer-profile-create-url')
        self.assertContains(response, 'printer_profiles.js?v=rc49-08b-2')
        self.assertNotContains(response, 'Instalar agora')
        self.assertEqual(AgentJob.objects.count(), 0)

    def test_list_and_detail_expose_versions_while_preserving_no_job_behavior(self):
        self.grant('add_printerprofile')
        self.grant('view_printerprofile')
        payload = {'friendly_name':'Shared Queue', 'description':'Accounting', 'reason':'Documented configuration', 'configuration':configuration()}
        created = self.client.post(reverse('printer-profile-create'), data=payload, content_type='application/json')
        self.assertEqual(created.status_code, 200)
        profile_id = created.json()['item']['id']
        listed = self.client.get(reverse('printer-profiles')).json()
        self.assertEqual(listed['items'][0]['current']['configuration']['connection']['type'], 'shared_unc')
        self.assertEqual(self.client.get(reverse('printer-profile-detail', kwargs={'pk':profile_id})).json()['item']['revisions'][0]['revision'], 1)
        self.assertEqual(AgentJob.objects.count(), 0)

    def test_csrf_rejects_mutation_without_token(self):
        self.client = Client(enforce_csrf_checks=True)
        self.client.force_login(self.user)
        self.grant('add_printerprofile')
        response = self.client.post(reverse('printer-profile-create'), data='{}', content_type='application/json')
        self.assertEqual(response.status_code, 403)


@unittest.skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
class PrinterProfilePostgreSQLConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def test_concurrent_edits_with_same_expected_revision_create_only_one_successor(self):
        actor = get_user_model().objects.create_superuser('printer-concurrency')
        profile, _ = create_printer_profile_revision(actor, friendly_name='Queue', description='',
            reason='Initial state', configuration=configuration())
        barrier = threading.Barrier(2)

        def revise(description):
            close_old_connections()
            try:
                local_actor = get_user_model().objects.get(pk=actor.pk)
                barrier.wait(timeout=5)
                try:
                    result, revision = create_printer_profile_revision(local_actor,
                        friendly_name='Queue', description=description, reason='Concurrent update',
                        configuration=configuration(), profile_id=profile.pk, expected_revision=1)
                    return ('created', revision.revision)
                except PrinterProfileError as exc:
                    return ('rejected', exc.code)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(revise, ['Changed A', 'Changed B']))

        self.assertEqual([status for status, _value in outcomes].count('created'), 1)
        self.assertEqual([status for status, _value in outcomes].count('rejected'), 1)
        self.assertEqual(PrinterProfileRevision.objects.filter(profile=profile).count(), 2)
        profile.refresh_from_db()
        self.assertEqual(profile.current_revision, 2)

    def test_revision_and_approval_with_shared_package_lock_order_completes_without_deadlock(self):
        actor = get_user_model().objects.create_superuser('printer-lock-order')
        package = SoftwarePackageRecord.objects.create(
            friendly_name='Approved driver bundle', package_type=SoftwarePackageRecord.TYPE_MSI,
            approval_status=SoftwarePackageRecord.STATUS_APPROVED, artifact_key='private/driver.msi',
            sha256='a' * 64, size_bytes=4096, artifact_revision=1, revision=1)
        config = configuration('tcp_ip', strategy='approved_package', name='Approved PCL',
                               architecture='x64', package_id=str(package.pk))
        profile, _ = create_printer_profile_revision(
            actor, friendly_name='Network Queue', description='', reason='Initial', configuration=config)
        barrier = threading.Barrier(2)

        def approve():
            close_old_connections()
            try:
                local_actor = get_user_model().objects.get(pk=actor.pk)
                barrier.wait(timeout=5)
                try:
                    approve_printer_profile_revision(local_actor, profile.pk, 1, 'Concurrent approval')
                    return 'approved'
                except PrinterProfileError as exc:
                    return exc.code
            finally:
                close_old_connections()

        def revise():
            close_old_connections()
            try:
                local_actor = get_user_model().objects.get(pk=actor.pk)
                barrier.wait(timeout=5)
                try:
                    create_printer_profile_revision(local_actor, friendly_name='Network Queue', description='Updated',
                        reason='Concurrent edit', configuration=config, profile_id=profile.pk, expected_revision=1)
                    return 'revised'
                except PrinterProfileError as exc:
                    return exc.code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(approve), pool.submit(revise)]
            outcomes = [future.result(timeout=15) for future in futures]
        self.assertIn('revised', outcomes)
        self.assertTrue('approved' in outcomes or 'revision_not_approvable' in outcomes)
        self.assertEqual(PrinterProfileRevision.objects.filter(profile=profile).count(), 2)
