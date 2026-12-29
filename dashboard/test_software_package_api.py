import hashlib
import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import close_old_connections, connection
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from agents.models import (AgentJob, AgentJobResultReceipt, AgentMachine, AuditEvent, InventorySnapshot,
                           SoftwareOperationReconciliation, SoftwarePackageOperation, SoftwarePackageRecord,
                           hash_agent_token)
from agents.internal_jobs import required_internal_capability, validate_internal_payload
from agents.software_operation_contract import (
    SoftwareOperationBlocked, create_software_operation_job,
    prepare_software_operation_snapshot,
)
from agents.software_package_storage import _encode_msi_table_stream_name
from agents.software_execution_profiles import package_profile_binding_matches


def msi_bytes(size=512):
    """Small OLE-like MSI fixture with the encoded CFB directory stream names."""
    data = bytearray(max(size, 512))
    data[:8] = bytes.fromhex('D0CF11E0A1B11AE1')
    data[26:28] = (3).to_bytes(2, 'little')
    data[28:30] = b'\xfe\xff'
    data[30:32] = (9).to_bytes(2, 'little')
    data[32:34] = (6).to_bytes(2, 'little')
    offset = 64
    for name in ('_Tables', '_Columns', '_StringPool', '_StringData'):
        encoded = _encode_msi_table_stream_name(name)
        data[offset:offset + len(encoded)] = encoded
        offset += len(encoded) + 1
    return bytes(data)


def exe_bytes(size=512):
    data = bytearray(max(size, 512))
    data[:2] = b'MZ'
    data[0x3C:0x40] = (128).to_bytes(4, 'little')
    data[128:132] = b'PE\0\0'
    data[134:136] = (1).to_bytes(2, 'little')
    data[150:152] = (2).to_bytes(2, 'little')
    return bytes(data)


def valid_msi_profile():
    product_code = '11111111-1111-4111-8111-111111111111'
    return {
        'schema_version': 1,
        'install': {'method': 'msi', 'arguments': [], 'product_code': product_code},
        'update': None,
        'uninstall': {'method': 'msi_product_code', 'product_code': product_code},
        'detection': {'method': 'msi_product_code', 'product_code': product_code},
        'expected_version': '1.2.3',
        'reboot_behavior': 'defer_to_policy',
    }


class SoftwarePackageApiTests(TransactionTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='nightowl-private-packages-')
        self.settings_override = override_settings(
            SECURE_SSL_REDIRECT=False,
            SESSION_COOKIE_SECURE=False,
            NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT=Path(self.temp.name) / 'private-store',
            NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_CONFIGURED=True,
            NIGHTOWL_SOFTWARE_PACKAGE_MAX_UPLOAD_BYTES=1024 * 1024,
            MEDIA_ROOT=Path(self.temp.name) / 'public-media',
            STATIC_ROOT=Path(self.temp.name) / 'public-static',
        )
        self.settings_override.enable()
        self.operator = get_user_model().objects.create_superuser('software-package-admin')
        self.client.force_login(self.operator)

    def tearDown(self):
        self.settings_override.disable()
        self.temp.cleanup()

    def upload(self, filename='setup.msi', content=None, friendly_name='Installer', client=None):
        client = client or self.client
        content = content if content is not None else msi_bytes()
        return client.post(reverse('software-package-create'), {
            'friendly_name': friendly_name,
            'version': '1.2.3',
            'description': 'Pilot installer',
            'file': SimpleUploadedFile(filename, content, content_type='application/octet-stream'),
        })

    def create_package(self, **kwargs):
        response = self.upload(**kwargs)
        self.assertEqual(response.status_code, 201, response.content)
        return SoftwarePackageRecord.objects.get(pk=response.json()['item']['id']), response

    def configure_msi_profile(self, package, revision=None, *, client=None, profile=None):
        return (client or self.client).post(reverse('software-package-profile', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': revision if revision is not None else package.revision,
                             'reason': 'Perfil documentado pelo fornecedor',
                             'execution_profile': profile or valid_msi_profile()}),
            content_type='application/json')

    def approve_package(self, package, client=None):
        return (client or self.client).post(reverse('software-package-approve', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision, 'reason': 'Revisão de artefato'}),
            content_type='application/json')

    def approve_profile(self, package, client=None):
        return (client or self.client).post(reverse('software-package-profile-approve', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision, 'reason': 'Revisão do perfil de execução'}),
            content_type='application/json')

    def test_create_msi_and_exe_streams_hashes_to_private_storage_and_downloads_authenticated(self):
        msi, response = self.create_package()
        self.assertEqual(msi.package_type, 'msi')
        self.assertEqual(msi.sha256, hashlib.sha256(msi_bytes()).hexdigest())
        self.assertEqual(msi.size_bytes, 512)
        self.assertEqual(response.json()['item']['approval_status'], 'draft')
        self.assertEqual(response.json()['item']['signature_status'], 'unknown')
        self.assertNotIn('private-store', response.json()['item']['download_url'])
        self.assertNotIn('artifact_key', response.json()['item'])
        private_path = Path(self.temp.name) / 'private-store' / msi.artifact_key
        self.assertTrue(private_path.is_file())
        self.assertNotIn('setup.msi', private_path.name)
        self.assertEqual(self.client.get('/media/' + msi.artifact_key).status_code, 404)

        exe_response = self.upload(filename='setup.exe', content=exe_bytes(), friendly_name='Client EXE')
        self.assertEqual(exe_response.status_code, 201, exe_response.content)
        exe = SoftwarePackageRecord.objects.get(pk=exe_response.json()['item']['id'])
        self.assertEqual(exe.package_type, 'exe')

        download = self.client.get(reverse('software-package-download', kwargs={'pk': msi.pk}))
        self.assertEqual(download.status_code, 200)
        self.assertEqual(download['Content-Type'], 'application/octet-stream')
        self.assertEqual(download['X-Content-Type-Options'], 'nosniff')
        self.assertIn('attachment', download['Content-Disposition'])
        self.assertEqual(b''.join(download.streaming_content), msi_bytes())
        download.close()

    def test_recognizes_msi_stream_names_in_windows_installer_encoded_form(self):
        response = self.upload(filename='winscp.msi', content=msi_bytes())
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['item']['package_type'], 'msi')
        package = SoftwarePackageRecord.objects.get(pk=response.json()['item']['id'])
        self.assertEqual(package.metadata['detected_format'], 'ole_msi_directory')

    def test_package_upload_persists_versioned_static_analysis_without_approving_signature(self):
        response = self.upload(filename='winscp.msi', content=msi_bytes())
        self.assertEqual(response.status_code, 201, response.content)
        item = response.json()['item']
        analysis = item['metadata']['analysis']
        self.assertEqual(analysis['schema_version'], 1)
        self.assertEqual(analysis['artifact_sha256'], item['sha256'])
        self.assertEqual(analysis['artifact_revision'], item['artifact_revision'])
        self.assertEqual(analysis['signature']['validation_status'], 'not_performed')
        self.assertEqual(item['approval_status'], SoftwarePackageRecord.STATUS_DRAFT)

    def test_reanalysis_is_audited_bound_to_current_artifact_and_does_not_change_approval(self):
        package, _ = self.create_package()
        package.approval_status = SoftwarePackageRecord.STATUS_APPROVED
        package.execution_profile_status = 'approved'
        package.save(update_fields=['approval_status', 'execution_profile_status', 'updated_at'])
        result = {
            'schema_version': 1, 'status': 'complete', 'analyzed_at': timezone.now().isoformat(),
            'artifact_size_bytes': package.size_bytes, 'fields': {'product_name': {
                'value': 'Detected Name', 'state': 'detected', 'source': 'MSI Property table.ProductName',
                'interpretation': '',
            }}, 'signature': {'metadata_present': False, 'validation_status': 'not_performed', 'candidates': [],
                             'note': 'Static only'},
            'profile_suggestions': {'operations': {}}, 'warnings': [],
        }
        with patch('dashboard.software_package_views.analyze_installer_file', return_value=result):
            response = self.client.post(reverse('software-package-analyze', kwargs={'pk': package.pk}),
                data=json.dumps({'revision': package.revision}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        package.refresh_from_db()
        self.assertEqual(package.metadata['analysis']['artifact_sha256'], package.sha256)
        self.assertEqual(package.metadata['analysis']['artifact_revision'], package.artifact_revision)
        self.assertEqual(package.metadata['analysis']['fields']['product_name']['source'],
                         'MSI Property table.ProductName')
        self.assertEqual(package.approval_status, SoftwarePackageRecord.STATUS_APPROVED)
        self.assertEqual(package.execution_profile_status, 'approved')
        event = AuditEvent.objects.get(event_type='software_package.analyzed')
        self.assertEqual(event.actor_name, self.operator.get_username())
        self.assertIn(package.sha256, event.description)

    def test_reanalysis_rejects_stale_revision_and_modified_artifact(self):
        package, _ = self.create_package()
        stale = self.client.post(reverse('software-package-analyze', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision + 1}), content_type='application/json')
        self.assertEqual(stale.status_code, 409)
        stored = Path(self.temp.name) / 'private-store' / package.artifact_key
        stored.write_bytes(msi_bytes(1024))
        invalid = self.client.post(reverse('software-package-analyze', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision}), content_type='application/json')
        self.assertEqual(invalid.status_code, 409)
        self.assertEqual(invalid.json()['error'], 'artifact_missing_or_integrity_failed')
        self.assertFalse(AuditEvent.objects.filter(event_type='software_package.analyzed').exists())

    def test_reanalysis_requires_package_edit_permission(self):
        package, _ = self.create_package()
        user = get_user_model().objects.create_user('software-analyzer-no-edit')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client()
        client.force_login(user)
        response = client.post(reverse('software-package-analyze', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision}), content_type='application/json')
        self.assertEqual(response.status_code, 403)

    def test_requires_file_and_rejects_fake_or_mismatched_binary_type(self):
        no_file = self.client.post(reverse('software-package-create'), {'friendly_name': 'No binary'})
        self.assertEqual(no_file.status_code, 400)
        self.assertEqual(no_file.json()['error'], 'file_required')
        fake = self.upload(filename='fake.exe', content=b'MZ but not a PE executable')
        self.assertEqual(fake.status_code, 400)
        self.assertEqual(fake.json()['error'], 'unrecognized_binary_format')
        generic_compound = bytearray(msi_bytes())
        generic_compound[64:160] = bytes(96)
        invalid_msi = self.upload(filename='not-an-msi.msi', content=bytes(generic_compound))
        self.assertEqual(invalid_msi.status_code, 400)
        self.assertEqual(invalid_msi.json()['error'], 'invalid_msi_compound_file')
        mismatch = self.upload(filename='renamed.exe', content=msi_bytes())
        self.assertEqual(mismatch.status_code, 400)
        self.assertEqual(mismatch.json()['error'], 'extension_content_mismatch')
        self.assertEqual(SoftwarePackageRecord.objects.count(), 0)
        self.assertFalse(any((Path(self.temp.name) / 'private-store' / '.staging').glob('*')))

    def test_enforces_configured_upload_limit_without_persisting_partial_record(self):
        response = self.upload(content=msi_bytes(1024 * 1024 + 1))
        self.assertEqual(response.status_code, 413)
        self.assertEqual(response.json()['error'], 'upload_too_large')
        self.assertEqual(SoftwarePackageRecord.objects.count(), 0)
        self.assertEqual(list((Path(self.temp.name) / 'private-store' / '.staging').glob('*')), [])

    def test_csrf_is_required_for_multipart_mutation(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.operator)
        client.get(reverse('software-inventory'))
        upload = {'friendly_name': 'CSRF installer', 'file': SimpleUploadedFile('csrf.msi', msi_bytes())}
        denied = client.post(reverse('software-package-create'), upload)
        self.assertEqual(denied.status_code, 403)
        token = client.cookies['csrftoken'].value
        allowed = client.post(reverse('software-package-create'), {
            'friendly_name': 'CSRF installer', 'file': SimpleUploadedFile('csrf.msi', msi_bytes()),
        }, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(allowed.status_code, 201, allowed.content)

    def test_homologated_operator_can_view_packages_but_cannot_mutate_without_catalog_permissions(self):
        user = get_user_model().objects.create_user('software-uploader')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        with override_settings(NIGHTOWL_TECHNICAL_USERNAMES={'software-uploader'}):
            client = Client()
            client.force_login(user)
            self.assertEqual(client.get(reverse('software-packages-data')).status_code, 200)
            package, _ = self.create_package()
            self.assertEqual(client.get(reverse('software-package-detail', kwargs={'pk': package.pk})).status_code, 200)
            user.user_permissions.add(Permission.objects.get(codename='view_softwarepackagerecord'))
            self.assertEqual(client.get(reverse('software-packages-data')).status_code, 200)
            self.assertEqual(client.get(reverse('software-package-detail', kwargs={'pk': package.pk})).status_code, 200)
            denied = self.upload(client=client)
            self.assertEqual(denied.status_code, 403)
            user.user_permissions.add(Permission.objects.get(codename='add_softwarepackagerecord'))
            created = self.upload(client=client)
            self.assertEqual(created.status_code, 201, created.content)
            package_id = created.json()['item']['id']
            self.assertEqual(client.get(reverse('software-package-download', kwargs={'pk': package_id})).status_code, 403)
            user.user_permissions.add(Permission.objects.get(codename='download_softwarepackage'))
            download = client.get(reverse('software-package-download', kwargs={'pk': package_id}))
            self.assertEqual(download.status_code, 200)
            download.close()

    def test_approval_fails_closed_when_storage_points_to_a_public_root(self):
        package, _ = self.create_package()
        with override_settings(NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT=Path(self.temp.name) / 'public-media'):
            response = self.client.post(reverse('software-package-approve', kwargs={'pk': package.pk}),
                data=json.dumps({'revision': 1, 'reason': 'Attempt approval without private storage'}),
                content_type='application/json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error'], 'storage_unconfigured')
        package.refresh_from_db()
        self.assertEqual(package.approval_status, SoftwarePackageRecord.STATUS_DRAFT)
        self.assertIsNone(package.approved_at)

    def test_approval_rejects_artifact_modified_after_upload(self):
        package, _ = self.create_package()
        stored = Path(self.temp.name) / 'private-store' / package.artifact_key
        stored.write_bytes(msi_bytes(1024))
        response = self.client.post(reverse('software-package-approve', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'reason': 'Detect altered artifact'}), content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'artifact_missing_or_integrity_failed')
        package.refresh_from_db()
        self.assertEqual(package.approval_status, SoftwarePackageRecord.STATUS_DRAFT)

    def test_edit_approval_revocation_and_delete_use_distinct_permissions(self):
        package, _ = self.create_package()
        user = get_user_model().objects.create_user('software-lifecycle-operator')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        with override_settings(NIGHTOWL_TECHNICAL_USERNAMES={'software-lifecycle-operator'}):
            client = Client()
            client.force_login(user)
            update_url = reverse('software-package-update', kwargs={'pk': package.pk})
            replace_url = reverse('software-package-replace', kwargs={'pk': package.pk})
            approve_url = reverse('software-package-approve', kwargs={'pk': package.pk})
            revoke_url = reverse('software-package-revoke', kwargs={'pk': package.pk})
            delete_url = reverse('software-package-delete', kwargs={'pk': package.pk})
            self.assertEqual(client.post(update_url, data=json.dumps({'revision': 1, 'friendly_name': 'Denied'}),
                                         content_type='application/json').status_code, 403)
            self.assertEqual(client.post(replace_url, {'revision': 1, 'reason': 'Denied',
                'file': SimpleUploadedFile('replacement.msi', msi_bytes())}).status_code, 403)
            for url in (approve_url, revoke_url, delete_url):
                self.assertEqual(client.post(url, data=json.dumps({'revision': 1, 'reason': 'Denied'}),
                                             content_type='application/json').status_code, 403)

            user.user_permissions.add(Permission.objects.get(codename='change_softwarepackagerecord'))
            updated = client.post(update_url, data=json.dumps({'revision': 1, 'friendly_name': 'Edited'}),
                                  content_type='application/json')
            self.assertEqual(updated.status_code, 200)
            self.assertEqual(updated.json()['item']['revision'], 2)
            replaced = client.post(replace_url, {'revision': 2, 'reason': 'Controlled replacement',
                'file': SimpleUploadedFile('replacement.msi', msi_bytes(1024))})
            self.assertEqual(replaced.status_code, 200, replaced.content)
            self.assertEqual(replaced.json()['item']['revision'], 3)

            user.user_permissions.add(Permission.objects.get(codename='approve_softwarepackage'))
            approved = client.post(approve_url, data=json.dumps({'revision': 3, 'reason': 'Operator approval'}),
                                  content_type='application/json')
            self.assertEqual(approved.status_code, 200, approved.content)
            self.assertEqual(approved.json()['item']['revision'], 4)
            user.user_permissions.add(Permission.objects.get(codename='revoke_softwarepackage'))
            revoked = client.post(revoke_url, data=json.dumps({'revision': 4, 'reason': 'Withdrawn'}),
                                 content_type='application/json')
            self.assertEqual(revoked.status_code, 200, revoked.content)
            self.assertEqual(revoked.json()['item']['revision'], 5)
            user.user_permissions.add(Permission.objects.get(codename='delete_softwarepackagerecord'))
            deleted = client.post(delete_url, data=json.dumps({'revision': 5, 'reason': 'Unused test record'}),
                                 content_type='application/json')
            self.assertEqual(deleted.status_code, 200, deleted.content)

    def test_metadata_update_approval_revoke_and_audit_snapshots(self):
        package, _ = self.create_package()
        update = self.client.post(reverse('software-package-update', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'friendly_name': 'Installer Renamed', 'version': '2.0', 'description': 'Reviewed'}),
            content_type='application/json')
        self.assertEqual(update.status_code, 200, update.content)
        self.assertEqual(update.json()['item']['revision'], 2)
        stale = self.client.post(reverse('software-package-update', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'friendly_name': 'Stale'}), content_type='application/json')
        self.assertEqual(stale.status_code, 409)

        approve = self.client.post(reverse('software-package-approve', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 2, 'reason': 'Assinatura e origem revisadas pelo operador'}),
            content_type='application/json')
        self.assertEqual(approve.status_code, 200, approve.content)
        self.assertEqual(approve.json()['item']['approval_status'], 'approved')
        revoke = self.client.post(reverse('software-package-revoke', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 3, 'reason': 'Retirado do catálogo'}), content_type='application/json')
        self.assertEqual(revoke.status_code, 200, revoke.content)
        self.assertEqual(revoke.json()['item']['approval_status'], 'revoked')
        events = list(AuditEvent.objects.filter(metadata__software_package_id=str(package.pk)).order_by('created_at'))
        self.assertEqual([event.event_type for event in events], [
            'software_package.created', 'software_package.metadata_updated',
            'software_package.approved', 'software_package.revoked',
        ])
        self.assertEqual(events[1].metadata['before']['friendly_name'], 'Installer')
        self.assertEqual(events[1].metadata['after']['friendly_name'], 'Installer Renamed')
        self.assertEqual(events[2].description, 'Assinatura e origem revisadas pelo operador')

    def test_replacement_changes_hash_removes_old_binary_and_invalidates_approval(self):
        package, _ = self.create_package()
        approve = self.client.post(reverse('software-package-approve', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'reason': 'Aprovado para catálogo'}), content_type='application/json')
        self.assertEqual(approve.status_code, 200)
        old_key, old_hash = package.artifact_key, package.sha256
        replaced = self.client.post(reverse('software-package-replace', kwargs={'pk': package.pk}), {
            'revision': 2, 'reason': 'Nova compilação validada',
            'file': SimpleUploadedFile('setup-v2.exe', exe_bytes(), content_type='application/octet-stream'),
        })
        self.assertEqual(replaced.status_code, 200, replaced.content)
        package.refresh_from_db()
        self.assertEqual(package.pk, UUID(replaced.json()['item']['id']))
        self.assertEqual(package.approval_status, 'draft')
        self.assertIsNone(package.approved_at)
        self.assertEqual(package.package_type, 'exe')
        self.assertNotEqual(package.sha256, old_hash)
        self.assertFalse((Path(self.temp.name) / 'private-store' / old_key).exists())
        replacement_event = AuditEvent.objects.get(event_type='software_package.artifact_replaced')
        self.assertEqual(replacement_event.metadata['before']['sha256'], old_hash)
        self.assertEqual(replacement_event.metadata['after']['sha256'], package.sha256)

    def test_profile_save_binds_hash_and_artifact_revision_and_requires_separate_approval(self):
        package, _ = self.create_package()
        self.assertEqual(self.approve_package(package).status_code, 200)
        package.refresh_from_db()
        configured = self.configure_msi_profile(package)
        self.assertEqual(configured.status_code, 200, configured.content)
        item = configured.json()['item']
        self.assertEqual(item['execution_profile_status'], 'draft')
        self.assertEqual(item['execution_profile_artifact_sha256'], package.sha256)
        self.assertEqual(item['execution_profile_artifact_revision'], package.artifact_revision)
        self.assertTrue(item['execution_profile_sha256'])
        package.refresh_from_db()
        self.assertEqual(package.approval_status, SoftwarePackageRecord.STATUS_APPROVED)
        self.assertEqual(package.execution_profile_status, 'draft')
        self.assertEqual(package.execution_profile_revision, 1)
        self.assertEqual(self.approve_profile(package).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(package.execution_profile_status, 'approved')
        self.assertTrue(package_profile_binding_matches(package))
        self.assertTrue(package.execution_profile_approved_by_id)
        detail = self.client.get(reverse('software-package-detail', kwargs={'pk': package.pk})).json()['item']
        self.assertTrue(detail['operation_readiness']['install'])
        self.assertFalse(detail['operation_readiness']['update'])
        events = list(AuditEvent.objects.filter(metadata__software_package_id=str(package.pk)).order_by('created_at'))
        self.assertIn('software_package.profile_updated', [event.event_type for event in events])
        self.assertIn('software_package.profile_approved', [event.event_type for event in events])
        profile_event = next(event for event in events if event.event_type == 'software_package.profile_updated')
        self.assertEqual(profile_event.metadata['after']['execution_profile_sha256'], package.execution_profile_sha256)

        revised_profile = valid_msi_profile()
        revised_profile['expected_version'] = '1.2.4'
        changed = self.configure_msi_profile(package, profile=revised_profile)
        self.assertEqual(changed.status_code, 200, changed.content)
        package.refresh_from_db()
        self.assertEqual(package.approval_status, SoftwarePackageRecord.STATUS_APPROVED)
        self.assertEqual(package.execution_profile_status, 'draft')
        self.assertIsNone(package.execution_profile_approved_at)
        self.assertIsNone(package.execution_profile_approved_by_id)
        self.assertEqual(changed.json()['item']['operation_readiness'], {
            'install': False, 'update': False, 'uninstall': False,
        })

    def test_profile_v3_accepts_multiple_exact_evidence_and_versionless_product(self):
        package, _ = self.create_package(filename='versionless.msi', friendly_name='Versionless MSI')
        profile = {
            'schema_version': 3,
            'install': {'method': 'msi', 'arguments': [],
                        'product_code': '11111111-1111-4111-8111-111111111111'},
            'update': None,
            'uninstall': None,
            'detection': {'mode': 'all', 'checks': [
                {'method': 'msi_product_code', 'product_code': '11111111-1111-4111-8111-111111111111'},
                {'method': 'registry_uninstall',
                 'registry_key': r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Versionless',
                 'display_name': 'Versionless App'},
            ]},
            'expected_version': '', 'reboot_behavior': 'defer_to_policy',
        }
        configured = self.configure_msi_profile(package, profile=profile)
        self.assertEqual(configured.status_code, 200, configured.content)
        saved = configured.json()['item']['execution_profile']
        self.assertEqual(saved['schema_version'], 3)
        self.assertEqual(len(saved['detection']['checks']), 2)
        self.assertEqual(saved['expected_version'], '')

    def test_legacy_profile_remains_readable_and_can_be_explicitly_replaced_by_v3(self):
        package, _ = self.create_package()
        self.assertEqual(self.configure_msi_profile(package, profile=valid_msi_profile()).status_code, 200)
        legacy = self.client.get(reverse('software-package-detail', kwargs={'pk': package.pk})).json()['item']
        self.assertEqual(legacy['execution_profile']['schema_version'], 1)
        package.refresh_from_db()
        v3 = {
            'schema_version': 3,
            'install': {'method': 'msi', 'arguments': [],
                        'product_code': valid_msi_profile()['install']['product_code']},
            'update': None,
            'uninstall': None,
            'detection': {'mode': 'all', 'checks': [
                {'method': 'msi_product_code', 'product_code': valid_msi_profile()['install']['product_code']},
                {'method': 'registry_uninstall',
                 'registry_key': r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\LegacyFixture',
                 'display_name': 'Legacy Fixture'},
            ]},
            'expected_version': '', 'reboot_behavior': 'defer_to_policy',
        }
        updated = self.configure_msi_profile(package, profile=v3)
        self.assertEqual(updated.status_code, 200, updated.content)
        current = self.client.get(reverse('software-package-detail', kwargs={'pk': package.pk})).json()['item']
        self.assertEqual(current['execution_profile']['schema_version'], 3)
        self.assertEqual(len(current['execution_profile']['detection']['checks']), 2)

    def test_package_detail_keeps_original_job_and_lists_reconciliation_separately(self):
        package, _ = self.create_package()
        endpoint = AgentMachine.objects.create(
            hostname='LAB-RECONCILIATION-HISTORY', machine_id='machine-reconciliation-history',
            agent_token_hash=hash_agent_token('history-token'), status=AgentMachine.STATUS_ONLINE,
        )
        job = AgentJob.objects.create(endpoint=endpoint, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            status=AgentJob.STATUS_FAILED, error_code='SOFTWARE_INSTALLED_STATE_UNCONFIRMED', exit_code=0,
            finished_at=timezone.now(), payload={'fixture': 'immutable-original'})
        operation = SoftwarePackageOperation.objects.create(
            request_id=UUID('e28c6229-3354-4b91-9e60-087ec31ccb7f'), job=job, endpoint=endpoint,
            endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id, package=package,
            operation='install', artifact_sha256=package.sha256, artifact_revision=package.artifact_revision,
            profile_revision=1, profile_sha256='a' * 64, operator=self.operator,
            authorization='test fixture', snapshot={'package': {'friendly_name': package.friendly_name}},
        )
        SoftwareOperationReconciliation.objects.create(
            operation=operation, job=job, package=package, endpoint_uuid_snapshot=endpoint.pk,
            machine_id_snapshot=endpoint.machine_id,
            outcome=SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED,
            evidence={'source': 'authenticated_software_collection', 'inventory_snapshot_id': 'fixture-snapshot',
                      'identity_method': 'package_name_and_publisher',
                      'observed': {'identity': 'Installer', 'present': True, 'version': '1.2.3', 'publisher': 'Vendor'}},
            evidence_sha256='b' * 64, actor=self.operator, actor_snapshot=self.operator.get_username(),
        )
        response = self.client.get(reverse('software-package-detail', kwargs={'pk': package.pk}))
        self.assertEqual(response.status_code, 200, response.content)
        original = response.json()['operations'][0]
        self.assertEqual(original['job_id'], str(job.pk))
        self.assertEqual(original['job_status'], AgentJob.STATUS_FAILED)
        self.assertEqual(original['job_error_code'], 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED')
        self.assertTrue(original['reconciliation_available'])
        self.assertEqual(original['reconciliations'][0]['outcome'],
                         SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED)
        job.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_FAILED)
        self.assertEqual(job.error_code, 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED')

    def test_profile_cannot_be_configured_until_a_binary_is_associated(self):
        package = SoftwarePackageRecord.objects.create(
            friendly_name='Metadata-only record', package_type=SoftwarePackageRecord.TYPE_MSI,
            created_by=self.operator,
        )
        response = self.configure_msi_profile(package)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['error'], 'file_required')
        package.refresh_from_db()
        self.assertEqual(package.execution_profile, {})
        self.assertEqual(package.execution_profile_revision, 0)

    def test_profile_approval_fails_closed_when_private_storage_is_unavailable(self):
        package, _ = self.create_package()
        self.assertEqual(self.approve_package(package).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.configure_msi_profile(package).status_code, 200)
        package.refresh_from_db()
        with override_settings(NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_CONFIGURED=False):
            response = self.approve_profile(package)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error'], 'storage_unconfigured')
        package.refresh_from_db()
        self.assertEqual(package.execution_profile_status, 'draft')
        self.assertIsNone(package.execution_profile_approved_at)

    def test_profile_configuration_has_separate_permissions_and_csrf(self):
        package, _ = self.create_package()
        user = get_user_model().objects.create_user('software-profile-operator')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client(enforce_csrf_checks=True)
        client.force_login(user)
        client.get(reverse('software-inventory'))
        body = {'revision': 1, 'reason': 'Profile config', 'execution_profile': valid_msi_profile()}
        url = reverse('software-package-profile', kwargs={'pk': package.pk})
        self.assertEqual(client.post(url, data=json.dumps(body), content_type='application/json').status_code, 403)
        user.user_permissions.add(Permission.objects.get(codename='configure_softwarepackageprofile'))
        token = client.cookies['csrftoken'].value
        self.assertEqual(client.post(url, data=json.dumps(body), content_type='application/json').status_code, 403)
        configured = client.post(url, data=json.dumps(body), content_type='application/json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(configured.status_code, 200, configured.content)
        approve_url = reverse('software-package-profile-approve', kwargs={'pk': package.pk})
        self.assertEqual(client.post(approve_url, data=json.dumps({'revision': 2, 'reason': 'No grant'}),
            content_type='application/json', HTTP_X_CSRFTOKEN=token).status_code, 403)
        user.user_permissions.add(Permission.objects.get(codename='approve_softwarepackageprofile'))
        package.refresh_from_db()
        denied_by_package_state = client.post(approve_url,
            data=json.dumps({'revision': package.revision, 'reason': 'Package remains draft'}),
            content_type='application/json', HTTP_X_CSRFTOKEN=token)
        self.assertEqual(denied_by_package_state.status_code, 409)

    def test_invalid_shell_like_or_msi_arguments_are_rejected_without_profile_change(self):
        package, _ = self.create_package()
        invalid = valid_msi_profile()
        invalid['install']['arguments'] = ['/qn & powershell.exe']
        response = self.configure_msi_profile(package, profile=invalid)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error'], 'msi_arguments_not_supported')
        package.refresh_from_db()
        self.assertEqual(package.execution_profile, {})
        self.assertEqual(package.execution_profile_revision, 0)
        registry_detection = valid_msi_profile()
        registry_detection['detection'] = {
            'method': 'registry_uninstall',
            'registry_key': r'SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\Example',
            'display_name': 'Example',
        }
        rejected_detection = self.configure_msi_profile(package, profile=registry_detection)
        self.assertEqual(rejected_detection.status_code, 400)
        self.assertEqual(rejected_detection.json()['error'], 'unsupported_detection_method')

    def test_exe_profile_requires_structured_arguments_and_constrained_paths(self):
        package, _ = self.create_package(filename='setup.exe', content=exe_bytes())
        profile = {
            'schema_version': 1,
            'install': {'method': 'exe', 'arguments': ['/S', '/norestart']},
            'update': {'method': 'vendor_exe', 'arguments': ['/upgrade']},
            'uninstall': {'method': 'vendor_exe', 'executable_path': r'%ProgramFiles%\Vendor\App\uninstall.exe', 'arguments': ['/quiet']},
            'detection': {'method': 'file_version', 'path': r'%ProgramFiles%\Vendor\App\app.exe'},
            'expected_version': '5.4.0', 'reboot_behavior': 'report_only',
        }
        saved = self.configure_msi_profile(package, profile=profile)
        self.assertEqual(saved.status_code, 200, saved.content)
        package.refresh_from_db()
        self.assertEqual(package.execution_profile['install']['arguments'], ['/S', '/norestart'])
        invalid = dict(profile)
        invalid['uninstall'] = {'method': 'vendor_exe', 'executable_path': r'%ProgramFiles%\..\cmd.exe', 'arguments': []}
        stale_revision = package.revision
        rejected = self.configure_msi_profile(package, revision=stale_revision, profile=invalid)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json()['error'], 'uninstall_path_invalid')

    def test_profile_approval_is_invalidated_by_artifact_replacement_and_revocation(self):
        package, _ = self.create_package()
        self.assertEqual(self.approve_package(package).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.configure_msi_profile(package).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.approve_profile(package).status_code, 200)
        package.refresh_from_db()
        old_artifact_revision = package.artifact_revision
        replaced = self.client.post(reverse('software-package-replace', kwargs={'pk': package.pk}), {
            'revision': package.revision, 'reason': 'Novo binário',
            'file': SimpleUploadedFile('v2.msi', msi_bytes(1024)),
        })
        self.assertEqual(replaced.status_code, 200, replaced.content)
        package.refresh_from_db()
        self.assertEqual(package.artifact_revision, old_artifact_revision + 1)
        self.assertEqual(package.execution_profile_status, 'draft')
        self.assertFalse(package_profile_binding_matches(package))
        self.assertEqual(self.approve_profile(package).status_code, 409)
        self.assertEqual(self.approve_package(package).status_code, 200)
        package.refresh_from_db()
        configured = self.configure_msi_profile(package)
        self.assertEqual(configured.status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.approve_profile(package).status_code, 200)
        package.refresh_from_db()
        revoked = self.client.post(reverse('software-package-revoke', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision, 'reason': 'Revogar pacote'}), content_type='application/json')
        self.assertEqual(revoked.status_code, 200)
        package.refresh_from_db()
        self.assertEqual(package.execution_profile_status, 'draft')

    def _approved_profile_package(self):
        package, _ = self.create_package()
        self.assertEqual(self.approve_package(package).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.configure_msi_profile(package).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.approve_profile(package).status_code, 200)
        package.refresh_from_db()
        return package

    def _endpoint_with_software_capability(self, capability=True, machine_id=None):
        from uuid import uuid4
        from django.utils import timezone
        token = 'synthetic-software-agent-token-' + uuid4().hex
        machine_id = machine_id or ('software-cap-machine-' + uuid4().hex)
        endpoint = AgentMachine.objects.create(
            hostname='SOFTWARE-CAP-TEST', machine_id=machine_id, agent_token_hash=hash_agent_token(token),
            status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(), agent_version='03c-a-test',
        )
        capabilities = ['software_msi_install:1', 'software_msi_update:1', 'software_msi_uninstall:1'] if capability else []
        InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(), received_at=timezone.now(),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                         'agent_version': endpoint.agent_version, 'agent': {'capabilities': capabilities}},
        )
        endpoint.test_agent_token = token
        return endpoint

    def test_versioned_software_operation_materializes_one_immutable_job_and_replays_idempotently(self):
        from uuid import uuid4
        from django.db.models import Count
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        request_id = str(uuid4())
        before_jobs = AgentJob.objects.count()
        operation, created = create_software_operation_job(
            self.operator, endpoint.pk, package.pk, 'install', request_id,
        )
        replay, replay_created = create_software_operation_job(
            self.operator, endpoint.pk, package.pk, 'install', request_id,
        )
        self.assertTrue(created)
        self.assertFalse(replay_created)
        self.assertEqual(operation.pk, replay.pk)
        self.assertEqual(operation.job_id, replay.job_id)
        self.assertEqual(AgentJob.objects.count(), before_jobs + 1)
        self.assertEqual(operation.job.payload, {
            'schema_version': 2,
            'operation_id': str(operation.pk),
            'operation': 'install',
            'request_id': request_id,
            'package_uuid': str(package.pk),
            'artifact_sha256': package.sha256,
            'artifact_revision': package.artifact_revision,
            'profile_revision': package.execution_profile_revision,
            'profile_sha256': package.execution_profile_sha256,
        })
        self.assertEqual(operation.endpoint_uuid_snapshot, endpoint.pk)
        self.assertEqual(operation.machine_id_snapshot, endpoint.machine_id)
        self.assertEqual(operation.operator_id, self.operator.pk)
        self.assertEqual(operation.snapshot['package']['artifact_sha256'], package.sha256)
        self.assertTrue(AuditEvent.objects.filter(event_type='software_package.operation_queued').exists())
        denied_delete = self.client.post(reverse('software-package-delete', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': package.revision, 'reason': 'Preserve operation history'}),
            content_type='application/json')
        self.assertEqual(denied_delete.status_code, 409)
        operation.snapshot = {**operation.snapshot, 'tampered': True}
        with self.assertRaisesMessage(ValueError, 'software_operation_snapshot_immutable'):
            operation.save()

    def test_operation_api_materializes_idempotently_but_default_gate_keeps_job_queued(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        url = reverse('api-software-operation-create', kwargs={
            'package_id': package.pk, 'endpoint_id': endpoint.pk,
        })
        request_id = str(uuid4())
        body = json.dumps({'request_id': request_id, 'operation': 'install'})
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.operator)
        csrf_denied = csrf_client.post(url, body, content_type='application/json')
        self.assertEqual(csrf_denied.status_code, 403)
        self.assertEqual(AgentJob.objects.count(), 0)
        first = self.client.post(url, body, content_type='application/json')
        replay = self.client.post(url, body, content_type='application/json')
        self.assertEqual(first.status_code, 202, first.content)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(first.json()['job_id'], replay.json()['job_id'])
        self.assertEqual(AgentJob.objects.count(), 1)
        operation = SoftwarePackageOperation.objects.get(pk=first.json()['operation_id'])
        agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
        pull = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(pull.json()['jobs'], [])
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_QUEUED)
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            pull = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(len(pull.json()['jobs']), 1)

    def test_software_operation_api_uses_homologated_operator_permission(self):
        from uuid import uuid4
        user = get_user_model().objects.create_user('limited-software-operator', is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename='execute_softwarepackageoperation'))
        client = Client()
        client.force_login(user)
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        url = reverse('api-software-operation-create', kwargs={
            'package_id': package.pk, 'endpoint_id': endpoint.pk,
        })
        body = {'request_id': str(uuid4()), 'operation': 'install'}
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            response = client.post(url, json.dumps({
                **body,
            }), content_type='application/json')
        self.assertEqual(response.status_code, 403, response.get('Location', response.content))
        self.assertEqual(AgentJob.objects.count(), 0)
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            response = client.post(url, json.dumps(body), content_type='application/json')
        self.assertEqual(response.status_code, 202, response.content)

    def test_operation_options_are_scoped_to_endpoint_and_capability_without_creating_jobs(self):
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        url = reverse('api-software-operation-options', kwargs={'endpoint_id': endpoint.pk})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(data['endpoint']['id'], str(endpoint.pk))
        self.assertEqual(data['endpoint']['machine_id'], endpoint.machine_id)
        item = next(row for row in data['items'] if row['id'] == str(package.pk))
        self.assertTrue(item['operations']['install']['available'])
        self.assertTrue(item['operations']['uninstall']['available'])
        self.assertFalse(item['operations']['update']['available'])
        self.assertEqual(AgentJob.objects.count(), 0)

        unsupported = self._endpoint_with_software_capability(capability=False)
        unsupported_data = self.client.get(reverse('api-software-operation-options', kwargs={
            'endpoint_id': unsupported.pk,
        })).json()
        unsupported_item = next(row for row in unsupported_data['items'] if row['id'] == str(package.pk))
        self.assertFalse(unsupported_item['operations']['install']['available'])
        self.assertEqual(unsupported_item['operations']['install']['reason'], 'agent_capability_unconfirmed')
        self.assertEqual(AgentJob.objects.count(), 0)

    def test_operation_options_distinguish_physical_identity_from_heartbeat_version(self):
        from datetime import timedelta
        from django.utils import timezone
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        heartbeat = InventorySnapshot.objects.get(machine=endpoint)
        heartbeat.raw_payload['agent_version'] = '03c-a-previous'
        heartbeat.save(update_fields=['raw_payload'])

        response = self.client.get(reverse('api-software-operation-options', kwargs={'endpoint_id': endpoint.pk}))
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertTrue(data['endpoint']['identity_valid'])
        self.assertFalse(data['endpoint']['agent_version_matches'])
        self.assertEqual(data['endpoint']['registered_agent_version'], endpoint.agent_version)
        self.assertEqual(data['endpoint']['heartbeat_agent_version'], '03c-a-previous')
        item = next(row for row in data['items'] if row['id'] == str(package.pk))
        self.assertFalse(item['operations']['install']['available'])
        self.assertEqual(item['operations']['install']['reason'], 'agent_capability_unconfirmed')
        with self.assertRaises(SoftwareOperationBlocked) as dispatch_blocked:
            create_software_operation_job(self.operator, endpoint.pk, package.pk, 'install', str(UUID(int=1)))
        self.assertEqual(dispatch_blocked.exception.code, 'agent_capability_unconfirmed')
        self.assertFalse(AgentJob.objects.exists())

        # A stale heartbeat and a duplicated machine_id remain identity blocks.
        heartbeat.received_at = timezone.now() - timedelta(minutes=16)
        heartbeat.save(update_fields=['received_at'])
        stale = self.client.get(reverse('api-software-operation-options', kwargs={'endpoint_id': endpoint.pk})).json()
        self.assertFalse(stale['endpoint']['identity_valid'])
        self.assertEqual(next(row for row in stale['items'] if row['id'] == str(package.pk))
                         ['operations']['install']['reason'], 'endpoint_identity_invalid')

        endpoint = self._endpoint_with_software_capability(machine_id=endpoint.machine_id)
        duplicate = self.client.get(reverse('api-software-operation-options', kwargs={'endpoint_id': endpoint.pk})).json()
        self.assertFalse(duplicate['endpoint']['identity_valid'])
        self.assertEqual(next(row for row in duplicate['items'] if row['id'] == str(package.pk))
                         ['operations']['install']['reason'], 'endpoint_identity_invalid')
        self.assertFalse(AgentJob.objects.exists())

    def test_operation_options_require_operator_and_do_not_require_campaign_flag(self):
        endpoint = self._endpoint_with_software_capability()
        user = get_user_model().objects.create_user('software-options-homologated')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client()
        client.force_login(user)
        with override_settings(NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=False,
                               NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=False):
            response = client.get(reverse('api-software-operation-options', kwargs={'endpoint_id': endpoint.pk}))
        self.assertEqual(response.status_code, 200, response.content)
        denied = Client().get(reverse('api-software-operation-options', kwargs={'endpoint_id': endpoint.pk}))
        self.assertIn(denied.status_code, (302, 403))

    def test_manual_operation_endpoint_search_is_bounded_and_operator_scoped(self):
        from uuid import uuid4
        # Machine IDs are UUIDs too. Full identity search must preserve this
        # exact match alongside the endpoint primary-key lookup path.
        endpoint = self._endpoint_with_software_capability(machine_id=str(uuid4()))
        user = get_user_model().objects.create_user('software-endpoint-search')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client()
        client.force_login(user)
        response = client.get(reverse('api-software-operation-endpoints'), {'q': endpoint.machine_id})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([item['id'] for item in response.json()['items']], [str(endpoint.pk)])
        by_uuid = client.get(reverse('api-software-operation-endpoints'), {'q': str(endpoint.pk)})
        self.assertEqual(by_uuid.status_code, 200, by_uuid.content)
        self.assertEqual([item['id'] for item in by_uuid.json()['items']], [str(endpoint.pk)])
        self.assertEqual(by_uuid.json()['items'][0]['machine_id'], endpoint.machine_id)
        self.assertFalse(AgentJob.objects.exists())
        denied = Client().get(reverse('api-software-operation-endpoints'))
        self.assertIn(denied.status_code, (302, 403))

    def test_manual_endpoint_uuid_query_matches_endpoint_uuid_and_machine_id_exactly(self):
        selected = self._endpoint_with_software_capability()
        machine_id_endpoint = self._endpoint_with_software_capability(machine_id=str(selected.pk))
        user = get_user_model().objects.create_user('software-endpoint-identity-collision')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client()
        client.force_login(user)

        by_endpoint_uuid = client.get(reverse('api-software-operation-endpoints'), {'q': str(selected.pk)})
        self.assertEqual(by_endpoint_uuid.status_code, 200, by_endpoint_uuid.content)
        self.assertEqual({item['id'] for item in by_endpoint_uuid.json()['items']},
                         {str(selected.pk), str(machine_id_endpoint.pk)})

        by_machine_id = client.get(reverse('api-software-operation-endpoints'), {'q': machine_id_endpoint.machine_id})
        self.assertEqual(by_machine_id.status_code, 200, by_machine_id.content)
        self.assertEqual({item['id'] for item in by_machine_id.json()['items']},
                         {str(selected.pk), str(machine_id_endpoint.pk)})
        self.assertFalse(AgentJob.objects.exists())

    def test_manual_endpoint_uuid_search_disambiguates_duplicate_hostnames(self):
        from uuid import uuid4
        from django.utils import timezone

        selected = self._endpoint_with_software_capability()
        duplicate = AgentMachine.objects.create(
            hostname=selected.hostname,
            machine_id='duplicate-' + uuid4().hex,
            agent_token_hash=hash_agent_token('duplicate-software-token-' + uuid4().hex),
            status=AgentMachine.STATUS_ONLINE,
            last_seen_at=timezone.now(),
            agent_version='03c-c-test',
        )
        user = get_user_model().objects.create_user('software-endpoint-uuid-search')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client()
        client.force_login(user)

        by_uuid = client.get(reverse('api-software-operation-endpoints'), {'q': str(selected.pk)})
        self.assertEqual(by_uuid.status_code, 200, by_uuid.content)
        self.assertEqual([item['id'] for item in by_uuid.json()['items']], [str(selected.pk)])

        by_hostname = client.get(reverse('api-software-operation-endpoints'), {'q': selected.hostname})
        self.assertEqual(by_hostname.status_code, 200, by_hostname.content)
        self.assertEqual({item['id'] for item in by_hostname.json()['items']},
                         {str(selected.pk), str(duplicate.pk)})
        self.assertFalse(AgentJob.objects.exists())

    def test_package_details_drawer_metadata_is_readable_to_homologated_operator(self):
        package = self._approved_profile_package()
        user = get_user_model().objects.create_user('software-drawer-homologated')
        user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        client = Client()
        client.force_login(user)
        response = client.get(reverse('software-package-detail', kwargs={'pk': package.pk}))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['item']['id'], str(package.pk))
        self.assertEqual(AgentJob.objects.count(), 0)

    def test_homologated_operator_can_run_manual_software_operation_and_revocation_is_rechecked(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        operator = get_user_model().objects.create_user('homologated-software-operator')
        operator.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, created = create_software_operation_job(
                operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
            self.assertTrue(created)
            self.assertEqual(operation.authorization, 'agents.use_homologated_operations')
            operator.user_permissions.clear()
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            self.assertEqual(agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs'], [])
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(operation.job.error_code, 'SOFTWARE_OPERATION_AUTHORIZATION_REVOKED')

    def test_agent_download_is_streamed_private_and_scoped_to_the_job_endpoint(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, _ = create_software_operation_job(
                self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            pull = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
            self.assertEqual(pull.status_code, 200)
            self.assertEqual(pull.json()['jobs'][0]['id'], str(operation.job_id))

            other, other_token = AgentMachine.create_with_token(
                hostname='SOFTWARE-OTHER', machine_id='software-other-machine',
                status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(), agent_version='03c-a-test',
            )
            url = reverse('agent-software-operation-artifact', kwargs={'job_id': operation.job_id})
            anonymous = Client().get(url)
            self.assertIn(anonymous.status_code, (401, 403))
            query_only = Client().get(url + '?token=' + endpoint.test_agent_token)
            self.assertIn(query_only.status_code, (401, 403))
            cross = Client(HTTP_AUTHORIZATION=f'Bearer {other_token}').get(url)
            self.assertEqual(cross.status_code, 404)
            downloaded = agent.get(url)
            self.assertEqual(downloaded.status_code, 200)
            self.assertTrue(downloaded.streaming)
            self.assertEqual(b''.join(downloaded.streaming_content), msi_bytes())
            self.assertEqual(downloaded['X-Software-Artifact-SHA256'], package.sha256)
            self.assertEqual(downloaded['Cache-Control'], 'private, no-store')
            self.assertTrue(AuditEvent.objects.filter(
                event_type='software_package.operation_artifact_downloaded', endpoint=endpoint,
            ).exists())
            self.assertFalse(AuditEvent.objects.filter(
                event_type='software_package.operation_artifact_downloaded', endpoint=other,
            ).exists())

    def test_revoked_package_is_cancelled_before_pull_and_active_operation_blocks_replacement(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, _ = create_software_operation_job(
                self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
        package.approval_status = SoftwarePackageRecord.STATUS_REVOKED
        package.save(update_fields=['approval_status'])
        agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            self.assertEqual(agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs'], [])
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(operation.job.error_code, 'SOFTWARE_OPERATION_AUTHORIZATION_REVOKED')
        self.assertTrue(AuditEvent.objects.filter(event_type='software_package.operation_dispatch_blocked').exists())

        # Active records prevent both replacement and permanent deletion even if
        # the legacy payload fields are absent.
        operation.job.status = AgentJob.STATUS_RUNNING
        operation.job.save(update_fields=['status'])
        replacement = self.client.post(reverse('software-package-replace', kwargs={'pk': package.pk}), {
            'revision': package.revision, 'reason': 'active operation test',
            'file': SimpleUploadedFile('new.msi', msi_bytes(1024)),
        })
        self.assertEqual(replacement.status_code, 409)

    def test_capability_revocation_before_pull_cancels_the_queued_operation(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, _ = create_software_operation_job(
                self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
            InventorySnapshot.objects.create(
                machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
                received_at=timezone.now(), raw_payload={
                    'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version, 'agent': {'capabilities': []},
                },
            )
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            self.assertEqual(agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs'], [])
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(operation.job.error_code, 'SOFTWARE_OPERATION_AUTHORIZATION_REVOKED')

    def test_operator_permission_revocation_before_pull_cancels_the_queued_operation(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        operator = get_user_model().objects.create_user('software-operation-revocable')
        operator.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
        operator = get_user_model().objects.get(pk=operator.pk)
        with override_settings(NIGHTOWL_TECHNICAL_USERNAMES={'software-operation-revocable'}):
            with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
                operation, _ = create_software_operation_job(
                    operator, endpoint.pk, package.pk, 'install', str(uuid4()),
                )
            operator.user_permissions.clear()
            operator = get_user_model().objects.get(pk=operator.pk)
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
                self.assertEqual(agent.get(
                    reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2',
                ).json()['jobs'], [])
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(operation.job.error_code, 'SOFTWARE_OPERATION_AUTHORIZATION_REVOKED')

    def test_artifact_integrity_is_rechecked_before_the_agent_receives_the_job(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, _ = create_software_operation_job(
                self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
            private_path = Path(self.temp.name) / 'private-store' / package.artifact_key
            private_path.write_bytes(msi_bytes(1024))
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            self.assertEqual(agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs'], [])
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(operation.job.error_code, 'SOFTWARE_OPERATION_AUTHORIZATION_REVOKED')

    def test_v2_ack_requires_verified_product_evidence_and_replay_is_idempotent(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, _ = create_software_operation_job(
                self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
            payload = operation.job.payload
            valid = {
                'schema_version': 2, 'operation_id': str(operation.pk), 'operation': 'install',
                'request_id': str(operation.request_id), 'package_uuid': str(package.pk),
                'artifact_sha256': package.sha256, 'artifact_revision': package.artifact_revision,
                'profile_revision': package.execution_profile_revision,
                'profile_sha256': package.execution_profile_sha256, 'phase': 'verified',
                'verified': True, 'success': True, 'exit_code': 0, 'reboot_pending': False,
                'evidence': {'method': 'msi_product_code',
                             'product_code': valid_msi_profile()['install']['product_code'],
                             'version': valid_msi_profile()['expected_version'], 'installed': True},
            }
            url = reverse('agent-jobs-result')
            base = {'job_id': str(operation.job_id), 'machine_id': endpoint.machine_id,
                    'status': 'completed', 'result': {'machine_id': endpoint.machine_id, 'output': valid,
                                                       'output_truncated': False,
                                                       'agent_version': '0.1.1.0-rc48'}}
            invalid = {**base, 'result': {'machine_id': endpoint.machine_id,
                      'output': {'schema_version': 2, 'success': True, 'exit_code': 0}}}
            rejected = agent.post(url, invalid, content_type='application/json', HTTP_IDEMPOTENCY_KEY='software-ack-invalid')
            self.assertEqual(rejected.status_code, 400)
            self.assertFalse(AgentJobResultReceipt.objects.filter(result_id='software-ack-invalid').exists())
            invalid_error = {**base, 'result': {**base['result'], 'error_code': 'invalid code!'}}
            rejected_error = agent.post(url, invalid_error, content_type='application/json',
                                        HTTP_IDEMPOTENCY_KEY='software-ack-invalid-error')
            self.assertEqual(rejected_error.status_code, 400, rejected_error.content)
            self.assertFalse(AgentJobResultReceipt.objects.filter(result_id='software-ack-invalid-error').exists())
            for _ in range(2):
                ack = agent.post(url, base, content_type='application/json', HTTP_IDEMPOTENCY_KEY='software-ack-valid')
                self.assertEqual(ack.status_code, 200, ack.content)
            operation.job.refresh_from_db()
            self.assertEqual(operation.job.status, AgentJob.STATUS_COMPLETED)
            self.assertEqual(AgentJobResultReceipt.objects.filter(result_id='software-ack-valid').count(), 1)

    def test_queued_software_operation_rejects_success_and_failure_ack_when_dispatch_is_disabled(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        operation, _ = create_software_operation_job(
            self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
        )
        self.assertFalse(settings.NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED)
        agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
        success_evidence = {
            'schema_version': 2, 'operation_id': str(operation.pk), 'operation': 'install',
            'request_id': str(operation.request_id), 'package_uuid': str(package.pk),
            'artifact_sha256': package.sha256, 'artifact_revision': package.artifact_revision,
            'profile_revision': package.execution_profile_revision,
            'profile_sha256': package.execution_profile_sha256, 'phase': 'verified',
            'verified': True, 'success': True, 'exit_code': 0, 'reboot_pending': False,
            'evidence': {'method': 'msi_product_code',
                         'product_code': valid_msi_profile()['install']['product_code'],
                         'version': valid_msi_profile()['expected_version'], 'installed': True},
        }
        url = reverse('agent-jobs-result')
        success_ack = agent.post(url, {
            'job_id': str(operation.job_id), 'machine_id': endpoint.machine_id,
            'status': 'completed',
            'result': {'machine_id': endpoint.machine_id, 'output': success_evidence},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='software-queued-success')
        self.assertEqual(success_ack.status_code, 409, success_ack.content)
        self.assertEqual(success_ack.json()['error'], 'software_operation_not_dispatched')
        failure_ack = agent.post(url, {
            'job_id': str(operation.job_id), 'machine_id': endpoint.machine_id,
            'status': 'failed', 'error_code': 'MSI_EXECUTION_FAILED',
            'result': {'machine_id': endpoint.machine_id, 'error_code': 'MSI_EXECUTION_FAILED'},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='software-queued-failure')
        self.assertEqual(failure_ack.status_code, 409, failure_ack.content)
        self.assertEqual(failure_ack.json()['error'], 'software_operation_not_dispatched')
        operation.job.refresh_from_db()
        self.assertEqual(operation.job.status, AgentJob.STATUS_QUEUED)
        self.assertFalse(AgentJobResultReceipt.objects.filter(
            result_id__in=['software-queued-success', 'software-queued-failure'],
        ).exists())

    def test_dispatched_software_operation_accepts_serialized_agent_envelope_and_replay(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            operation, _ = create_software_operation_job(
                self.operator, endpoint.pk, package.pk, 'install', str(uuid4()),
            )
            agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
            dispatched = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
            self.assertEqual(len(dispatched.json()['jobs']), 1)
            evidence = {
                'schema_version': 2, 'operation_id': str(operation.pk), 'operation': 'install',
                'request_id': str(operation.request_id), 'package_uuid': str(package.pk),
                'artifact_sha256': package.sha256, 'artifact_revision': package.artifact_revision,
                'profile_revision': package.execution_profile_revision,
                'profile_sha256': package.execution_profile_sha256, 'phase': 'verified',
                'verified': True, 'success': True, 'exit_code': 0, 'reboot_pending': False,
                'evidence': {'method': 'msi_product_code',
                             'product_code': valid_msi_profile()['install']['product_code'],
                             'version': valid_msi_profile()['expected_version'], 'installed': True},
            }
            ack_payload = {
                'job_id': str(operation.job_id), 'machine_id': endpoint.machine_id,
                'status': 'completed',
                'result': {'machine_id': endpoint.machine_id, 'output': evidence,
                           'output_truncated': False, 'agent_version': '0.1.1.0-rc48'},
            }
            url = reverse('agent-jobs-result')
            ack = agent.post(url, ack_payload, content_type='application/json',
                             HTTP_IDEMPOTENCY_KEY='software-valid-error-code')
            self.assertEqual(ack.status_code, 200, ack.content)
            replay = agent.post(url, ack_payload, content_type='application/json',
                                HTTP_IDEMPOTENCY_KEY='software-valid-error-code')
            self.assertEqual(replay.status_code, 200, replay.content)
            self.assertTrue(replay.json()['duplicate'])
            operation.job.refresh_from_db()
            self.assertEqual(operation.job.status, AgentJob.STATUS_COMPLETED)
            self.assertEqual(AgentJobResultReceipt.objects.filter(result_id='software-valid-error-code').count(), 1)

    def test_legacy_install_software_v1_payload_and_capability_contract_remain_unchanged(self):
        payload = {'package_id': 'legacy-package_1'}
        with override_settings(NIGHTOWL_APPROVED_SOFTWARE_IDS=['legacy-package_1']):
            self.assertEqual(validate_internal_payload('install_software', payload), payload)
        self.assertEqual(required_internal_capability('install_software', payload), 'install_software')
        self.assertEqual(required_internal_capability('install_software', {
            'schema_version': 2, 'operation': 'install', 'operation_id': '00000000-0000-4000-8000-000000000001',
            'request_id': '00000000-0000-4000-8000-000000000002',
            'package_uuid': '00000000-0000-4000-8000-000000000003',
            'artifact_sha256': 'a' * 64, 'artifact_revision': 1,
            'profile_revision': 1, 'profile_sha256': 'b' * 64,
        }), 'software_msi_install:1')

    def test_operation_snapshot_binds_endpoint_package_profile_and_request_without_creating_job(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        request_id = str(uuid4())
        before = AgentJob.objects.count()
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            first = prepare_software_operation_snapshot(self.operator, endpoint.pk, package.pk, 'install', request_id)
            replay = prepare_software_operation_snapshot(self.operator, endpoint.pk, package.pk, 'install', request_id)
        self.assertEqual(first['request_id'], request_id)
        self.assertEqual(replay['request_id'], request_id)
        self.assertEqual(first['endpoint'], {'uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id})
        self.assertEqual(first['package']['uuid'], str(package.pk))
        self.assertEqual(first['package']['artifact_sha256'], package.sha256)
        self.assertEqual(first['package']['artifact_revision'], package.artifact_revision)
        self.assertEqual(first['package']['profile_revision'], package.execution_profile_revision)
        self.assertEqual(first['package']['profile_sha256'], package.execution_profile_sha256)
        self.assertEqual(first['package']['profile_status'], 'approved')
        self.assertTrue(first['package']['profile_approved_at'])
        self.assertEqual(first['package']['profile_approved_by'], str(self.operator.pk))
        self.assertEqual(first['operator']['id'], str(self.operator.pk))
        self.assertEqual(first['operator']['authorization'], 'agents.use_homologated_operations')
        self.assertEqual(AgentJob.objects.count(), before)

    def test_operation_snapshot_requires_explicit_permission_and_configured_operation(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        user = get_user_model().objects.create_user('software-operation-operator', is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename='execute_softwarepackageoperation'))
        with override_settings(NIGHTOWL_TECHNICAL_USERNAMES={'software-operation-operator'}):
            with self.assertRaises(PermissionDenied):
                prepare_software_operation_snapshot(user, endpoint.pk, package.pk, 'install', str(uuid4()))
            user.user_permissions.add(Permission.objects.get(codename='use_homologated_operations'))
            user = get_user_model().objects.get(pk=user.pk)
            with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
                with self.assertRaises(SoftwareOperationBlocked) as unconfigured:
                    prepare_software_operation_snapshot(user, endpoint.pk, package.pk, 'update', str(uuid4()))
                with self.assertRaises(SoftwareOperationBlocked) as unsupported:
                    prepare_software_operation_snapshot(user, endpoint.pk, package.pk, 'shell', str(uuid4()))
        self.assertEqual(unconfigured.exception.code, 'operation_not_configured')
        self.assertEqual(unsupported.exception.code, 'operation_unsupported')

    def test_operation_snapshot_fails_closed_for_missing_capability_or_dispatch_gate(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability(capability=False)
        before = AgentJob.objects.count()
        with self.assertRaises(SoftwareOperationBlocked) as blocked:
            prepare_software_operation_snapshot(self.operator, endpoint.pk, package.pk, 'install', str(uuid4()))
        self.assertEqual(blocked.exception.code, 'agent_capability_unconfirmed')
        self.assertEqual(AgentJob.objects.count(), before)

    def test_operation_snapshot_rejects_ambiguous_identity_and_active_job(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._endpoint_with_software_capability()
        duplicate = AgentMachine.objects.create(
            hostname='OTHER-HOST', machine_id=endpoint.machine_id, agent_token_hash='d' * 64,
        )
        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            with self.assertRaises(SoftwareOperationBlocked) as blocked:
                prepare_software_operation_snapshot(self.operator, endpoint.pk, package.pk, 'install', str(uuid4()))
            self.assertEqual(blocked.exception.code, 'endpoint_identity_invalid')
            duplicate.delete()
            AgentJob.objects.create(endpoint=endpoint, job_type=AgentJob.TYPE_PING, status=AgentJob.STATUS_RUNNING)
            with self.assertRaises(SoftwareOperationBlocked) as conflict:
                prepare_software_operation_snapshot(self.operator, endpoint.pk, package.pk, 'install', str(uuid4()))
        self.assertEqual(conflict.exception.code, 'endpoint_job_conflict')
        self.assertEqual(AgentJob.objects.filter(endpoint=endpoint).count(), 1)

    def test_active_or_historical_install_job_prevents_replacement_and_permanent_delete(self):
        package, _ = self.create_package()
        endpoint = AgentMachine.objects.create(hostname='PKG-TEST', machine_id='pkg-test-machine', agent_token_hash='a' * 64)
        job = AgentJob.objects.create(endpoint=endpoint, job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            status=AgentJob.STATUS_RUNNING, payload={'software_package_id': str(package.pk)})
        old_key = package.artifact_key
        replacement = self.client.post(reverse('software-package-replace', kwargs={'pk': package.pk}), {
            'revision': 1, 'reason': 'Replace during operation',
            'file': SimpleUploadedFile('new.msi', msi_bytes(1024)),
        })
        self.assertEqual(replacement.status_code, 409)
        denied_delete = self.client.post(reverse('software-package-delete', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'reason': 'Delete during operation'}), content_type='application/json')
        self.assertEqual(denied_delete.status_code, 409)
        self.assertTrue((Path(self.temp.name) / 'private-store' / old_key).is_file())
        job.status = AgentJob.STATUS_FAILED
        job.save(update_fields=['status'])
        historical = self.client.post(reverse('software-package-delete', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'reason': 'Delete used installer'}), content_type='application/json')
        self.assertEqual(historical.status_code, 409)
        self.assertEqual(historical.json()['error'], 'package_has_operational_history')
        package.refresh_from_db()
        self.assertTrue((Path(self.temp.name) / 'private-store' / package.artifact_key).is_file())

    def test_unused_record_can_be_deleted_but_immutable_audit_snapshot_remains(self):
        package, _ = self.create_package()
        package_id, artifact_key, old_hash = str(package.pk), package.artifact_key, package.sha256
        response = self.client.post(reverse('software-package-delete', kwargs={'pk': package.pk}),
            data=json.dumps({'revision': 1, 'reason': 'Cadastro criado por engano'}), content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(SoftwarePackageRecord.objects.filter(pk=package.pk).exists())
        self.assertFalse((Path(self.temp.name) / 'private-store' / artifact_key).exists())
        event = AuditEvent.objects.get(event_type='software_package.deleted')
        self.assertEqual(event.metadata['software_package_id'], package_id)
        self.assertEqual(event.metadata['before']['sha256'], old_hash)
        self.assertEqual(event.description, 'Cadastro criado por engano')

    def _campaign_endpoint(self, index, *, online=True, capability='software_msi_install:1'):
        from django.utils import timezone
        token = f'campaign-agent-token-{index}'
        endpoint = AgentMachine.objects.create(
            hostname=f'SOFTWARE-CAMPAIGN-{index:04d}', machine_id=f'software-campaign-machine-{index:04d}',
            agent_token_hash=hash_agent_token(token), status=AgentMachine.STATUS_ONLINE if online else AgentMachine.STATUS_OFFLINE,
            last_seen_at=timezone.now() if online else None, agent_version='03c-d-test',
        )
        if online:
            InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
                collected_at=timezone.now(), received_at=timezone.now(),
                raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version,
                    'agent': {'capabilities': [capability]}})
        return endpoint

    def _approved_exe_profile_package(self):
        package, _ = self.create_package(filename='campaign-setup.exe', content=exe_bytes(),
                                         friendly_name='Synthetic campaign EXE')
        self.assertEqual(self.approve_package(package).status_code, 200)
        package.refresh_from_db()
        profile = {
            'schema_version': 2,
            'install': {'method': 'exe', 'arguments': ['/quiet'], 'timeout_seconds': 90,
                        'accepted_exit_codes': [0], 'reboot_exit_codes': []},
            'update': None, 'uninstall': None,
            'detection': {'method': 'registry_value', 'hive': 'HKLM', 'view': 'registry64',
                          'key': r'SOFTWARE\Vendor\Campaign', 'value_name': 'DisplayVersion'},
            'expected_version': '2.0.0', 'reboot_behavior': 'report_only',
        }
        self.assertEqual(self.configure_msi_profile(package, profile=profile).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self.approve_profile(package).status_code, 200)
        return SoftwarePackageRecord.objects.get(pk=package.pk)

    def test_failed_exe_ack_retains_exit_code_and_bound_detection_evidence(self):
        from uuid import uuid4
        from agents.software_operation_contract import _exe_detection_identity
        package = self._approved_exe_profile_package()
        endpoint = self._endpoint_with_software_capability()
        heartbeat = InventorySnapshot.objects.filter(machine=endpoint).latest('received_at')
        heartbeat.raw_payload['agent']['capabilities'] = ['software_exe_install:1']
        heartbeat.save(update_fields=['raw_payload'])
        operation, _ = create_software_operation_job(self.operator, endpoint.pk, package.pk, 'install', str(uuid4()))
        job = operation.job
        job.status = AgentJob.STATUS_SENT
        job.dispatched_at = timezone.now()
        job.save(update_fields=['status', 'dispatched_at'])
        detection = operation.snapshot['package']['profile']['detection']
        evidence = {'method': 'registry_value', 'identity': _exe_detection_identity(detection),
                    'state': 'present', 'version': '1.9.0', 'installed': True}
        output = {**job.payload, 'phase': 'verification', 'verified': False, 'success': False,
                  'error_code': 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED', 'exit_code': 0,
                  'reboot_pending': False, 'evidence': evidence}
        agent = Client(HTTP_AUTHORIZATION=f'Bearer {endpoint.test_agent_token}')
        body = {'job_id': str(job.pk), 'machine_id': endpoint.machine_id, 'status': 'failed',
                'exit_code': 0, 'result': {'machine_id': endpoint.machine_id, 'output': output,
                                            'output_truncated': False, 'agent_version': endpoint.agent_version}}
        response = agent.post(reverse('agent-jobs-result'), body, content_type='application/json',
                              HTTP_IDEMPOTENCY_KEY='exe-detection-evidence')
        self.assertEqual(response.status_code, 200, response.content)
        job.refresh_from_db()
        self.assertEqual((job.status, job.exit_code, job.error_code),
                         ('failed', 0, 'SOFTWARE_INSTALLED_STATE_UNCONFIRMED'))
        self.assertEqual(job.result['output']['evidence'], evidence)
        from agents.software_operation_contract import validate_software_operation_failure
        output['evidence'] = {**evidence, 'identity': 'different-target'}
        with self.assertRaises(ValueError):
            validate_software_operation_failure(job, body['result'])

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=False,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=True,
    )
    def test_campaign_requires_signed_preflight_freezes_targets_and_does_not_materialize_jobs(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        online = self._campaign_endpoint(1)
        offline = self._campaign_endpoint(2, online=False)
        base = {
            'package_id': str(package.pk), 'operation': 'install',
            'endpoint_ids': [str(online.pk), str(offline.pk)], 'scheduled_at': 'immediate',
            'timezone': 'America/Sao_Paulo', 'concurrency_limit': 1,
        }
        preview_url = reverse('software-campaign-preview')
        created_url = reverse('software-campaign-create')
        preview = self.client.post(preview_url, json.dumps(base), content_type='application/json')
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual(preview.json()['summary']['queued'], 1)
        self.assertEqual(preview.json()['summary']['waiting_online'], 1)
        token = preview.json()['preflight_token']
        snapshot_sha256 = preview.json()['preflight_snapshot_sha256']
        tampered = {**base, 'endpoint_ids': [str(offline.pk)], 'request_id': str(uuid4()),
                    'confirmation': True, 'reason': 'Teste', 'preflight_token': token,
                    'preflight_snapshot_sha256': snapshot_sha256}
        rejected = self.client.post(created_url, json.dumps(tampered), content_type='application/json')
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()['error'], 'campaign_preflight_mismatch')
        self.assertEqual(AgentJob.objects.count(), 0)

        payload = {**base, 'request_id': str(uuid4()), 'confirmation': True,
                   'reason': 'Campanha sintética de teste', 'preflight_token': token,
                   'preflight_snapshot_sha256': snapshot_sha256}
        first = self.client.post(created_url, json.dumps(payload), content_type='application/json')
        replay = self.client.post(created_url, json.dumps(payload), content_type='application/json')
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertFalse(replay.json()['created'])
        self.assertEqual(first.json()['campaign']['id'], replay.json()['campaign']['id'])
        campaign_id = first.json()['campaign']['id']
        targets = list(__import__('agents.models', fromlist=['SoftwareDeploymentTarget']).SoftwareDeploymentTarget.objects
            .filter(campaign_id=campaign_id).order_by('hostname_snapshot'))
        self.assertEqual([target.state for target in targets], ['ready', 'waiting_online'])
        self.assertEqual(AgentJob.objects.count(), 0)
        self.assertEqual(targets[0].identity_snapshot['endpoint_uuid'], str(online.pk))
        self.assertEqual(targets[0].machine_id_snapshot, online.machine_id)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_campaign_full_pull_profile_download_ack_and_completion_for_msi_and_exe(self):
        from uuid import uuid4
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import process_software_deployment_campaigns
        from agents.software_operation_contract import _exe_detection_identity

        fixtures = [
            ('msi', self._approved_profile_package(), 'software_msi_install:1', msi_bytes()),
            ('exe', self._approved_exe_profile_package(), 'software_exe_install:1', exe_bytes()),
        ]
        for index, (kind, package, capability, artifact_bytes) in enumerate(fixtures, start=40):
            with self.subTest(package_type=kind):
                endpoint = self._campaign_endpoint(index, capability=capability)
                body = {'package_id': str(package.pk), 'operation': 'install',
                        'endpoint_ids': [str(endpoint.pk)], 'scheduled_at': 'immediate',
                        'timezone': 'America/Sao_Paulo', 'concurrency_limit': 1}
                preview = self.client.post(reverse('software-campaign-preview'), json.dumps(body),
                                           content_type='application/json')
                self.assertEqual(preview.status_code, 200, preview.content)
                create = {**body, 'request_id': str(uuid4()), 'confirmation': True,
                          'reason': f'Contract cycle {kind}',
                          'preflight_token': preview.json()['preflight_token'],
                          'preflight_snapshot_sha256': preview.json()['preflight_snapshot_sha256']}
                created = self.client.post(reverse('software-campaign-create'), json.dumps(create),
                                           content_type='application/json')
                self.assertEqual(created.status_code, 201, created.content)
                campaign = SoftwareDeploymentCampaign.objects.get(pk=created.json()['campaign']['id'])
                target = campaign.targets.get()
                self.assertEqual(process_software_deployment_campaigns(dry_run=False)['admitted'], 1)
                target.refresh_from_db()
                job = target.current_job
                self.assertEqual(job.status, AgentJob.STATUS_QUEUED)

                agent = Client(HTTP_AUTHORIZATION=f'Bearer campaign-agent-token-{index}')
                profile_url = reverse('agent-software-operation-profile', kwargs={'job_id': job.pk})
                artifact_url = reverse('agent-software-operation-artifact', kwargs={'job_id': job.pk})
                self.assertEqual(agent.get(profile_url).status_code, 404,
                                 'A queued operation cannot expose its profile before dispatch.')
                pulled = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
                self.assertEqual(pulled.status_code, 200, pulled.content)
                self.assertEqual(len(pulled.json()['jobs']), 1)
                job.refresh_from_db()
                self.assertEqual(job.status, AgentJob.STATUS_SENT)

                # Turning off dispatch flags stops new pulls; it must not
                # strand an operation the agent has already received.
                with override_settings(
                    NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=False,
                    NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=False,
                    NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=False,
                ):
                    profile_response = agent.get(profile_url)
                    self.assertEqual(profile_response.status_code, 200, profile_response.content)
                    self.assertEqual(profile_response.json()['package_type'], kind)
                    artifact_response = agent.get(artifact_url)
                    self.assertEqual(artifact_response.status_code, 200)
                    self.assertEqual(b''.join(artifact_response.streaming_content), artifact_bytes)
                    artifact_response.close()

                process_software_deployment_campaigns(dry_run=False)
                target.refresh_from_db()
                self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_SENT)
                self.assertEqual(target.attempt_count, 1)
                payload = job.payload
                if kind == SoftwarePackageRecord.TYPE_MSI:
                    detection = {'method': 'msi_product_code',
                                 'product_code': package.execution_profile['detection']['product_code'],
                                 'version': package.execution_profile['expected_version'], 'installed': True}
                else:
                    exe_detection = package.execution_profile['detection']
                    detection = {'method': exe_detection['method'],
                                 'identity': _exe_detection_identity(exe_detection), 'state': 'present',
                                 'version': package.execution_profile['expected_version'], 'installed': True}
                output = {**payload, 'phase': 'verified', 'verified': True, 'success': True,
                          'exit_code': 0, 'reboot_pending': False, 'evidence': detection}
                ack_payload = {'job_id': str(job.pk), 'machine_id': endpoint.machine_id, 'status': 'completed',
                    'result': {'machine_id': endpoint.machine_id, 'output': output,
                               'output_truncated': False, 'agent_version': endpoint.agent_version}}
                ack = agent.post(reverse('agent-jobs-result'), ack_payload, content_type='application/json',
                                 HTTP_IDEMPOTENCY_KEY=f'campaign-cycle-{kind}-{index}')
                self.assertEqual(ack.status_code, 200, ack.content)
                process_software_deployment_campaigns(dry_run=False)
                target.refresh_from_db()
                campaign.refresh_from_db()
                self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_SUCCEEDED)
                self.assertEqual(campaign.state, SoftwareDeploymentCampaign.STATE_COMPLETED)

    @override_settings(NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True)
    def test_campaign_confirmation_rejects_changed_endpoint_preflight_snapshot(self):
        from uuid import uuid4
        package = self._approved_profile_package()
        endpoint = self._campaign_endpoint(41)
        body = {'package_id': str(package.pk), 'operation': 'install',
                'endpoint_ids': [str(endpoint.pk)], 'scheduled_at': 'immediate',
                'timezone': 'America/Sao_Paulo', 'concurrency_limit': 1}
        preview = self.client.post(reverse('software-campaign-preview'), json.dumps(body),
                                   content_type='application/json')
        self.assertEqual(preview.status_code, 200, preview.content)
        endpoint.status = AgentMachine.STATUS_OFFLINE
        endpoint.save(update_fields=['status'])
        create = {**body, 'request_id': str(uuid4()), 'confirmation': True, 'reason': 'Rejeitar estado alterado',
                  'preflight_token': preview.json()['preflight_token'],
                  'preflight_snapshot_sha256': preview.json()['preflight_snapshot_sha256']}
        response = self.client.post(reverse('software-campaign-create'), json.dumps(create),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error'], 'campaign_preflight_snapshot_changed')

    def test_campaign_never_uses_inventory_from_a_different_machine_identity(self):
        from agents.software_deployment_campaigns import _already_satisfied, _current_inventory_snapshot
        package = self._approved_profile_package()
        endpoint = self._campaign_endpoint(42)
        snapshot = InventorySnapshot.objects.get(machine=endpoint)
        snapshot.raw_payload = {**snapshot.raw_payload, 'machine_id': 'former-machine-id'}
        snapshot.installed_software = [{'product_code': valid_msi_profile()['detection']['product_code'],
                                        'version': valid_msi_profile()['expected_version']}]
        snapshot.save(update_fields=['raw_payload', 'installed_software'])
        self.assertIsNone(_current_inventory_snapshot(endpoint))
        self.assertFalse(_already_satisfied(endpoint, package, 'install'))

    def test_ambiguous_reconciliation_uses_frozen_profile_and_requires_post_attempt_inventory(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _reconcile_inconclusive_inventory

        campaign, target, _run_round, now = self._running_campaign_fixture(7210)
        InventorySnapshot.objects.filter(machine=target.endpoint).delete()
        dispatch_at = now - timedelta(minutes=5)
        attempt = SoftwareDeploymentAttempt.objects.create(
            target=target, ordinal=1, request_id=uuid4(), outcome='inconclusive',
            dispatched_at=dispatch_at,
        )
        target.state = SoftwareDeploymentTarget.STATE_INCONCLUSIVE
        target.last_result_snapshot = {'job_status': AgentJob.STATUS_TIMED_OUT}
        target.save(update_fields=['state', 'last_result_snapshot'])
        frozen_profile = campaign.package_snapshot['profile']

        # A matching sample from before dispatch is insufficient.
        InventorySnapshot.objects.create(machine=target.endpoint, hostname=target.hostname_snapshot,
            collected_at=dispatch_at - timedelta(seconds=1), received_at=now - timedelta(seconds=2),
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': target.machine_id_snapshot},
            installed_software=[{'product_code': frozen_profile['detection']['product_code'],
                                 'version': frozen_profile['expected_version']}])
        self.assertFalse(_reconcile_inconclusive_inventory(target, now))

        # The live package profile can change after the campaign; reconciliation
        # must still evaluate the profile frozen in package_snapshot.
        package = campaign.package
        SoftwarePackageRecord.objects.filter(pk=package.pk).update(
            execution_profile={**package.execution_profile, 'expected_version': '9.9.9'})
        InventorySnapshot.objects.create(machine=target.endpoint, hostname=target.hostname_snapshot,
            collected_at=dispatch_at + timedelta(seconds=1), received_at=now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': target.machine_id_snapshot},
            installed_software=[{'product_code': frozen_profile['detection']['product_code'],
                                 'version': frozen_profile['expected_version']}])
        reconciled = _reconcile_inconclusive_inventory(target, now)
        self.assertTrue(reconciled, {
            'target_state': target.state, 'snapshot': target.last_result_snapshot,
            'package_snapshot': campaign.package_snapshot, 'dispatch_at': attempt.dispatched_at.isoformat(),
            'inventories': list(InventorySnapshot.objects.filter(machine=target.endpoint).values(
                'collected_at', 'received_at', 'raw_payload', 'installed_software')),
        })
        target.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_ALREADY_SATISFIED)
        self.assertEqual(attempt.result_snapshot['reconciliation_evidence']['expected_version'],
                         frozen_profile['expected_version'])

    def test_generic_inventory_absence_does_not_prove_campaign_uninstall(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _reconcile_inconclusive_inventory

        campaign, target, _run_round, now = self._running_campaign_fixture(7211, operation='uninstall')
        dispatch_at = now - timedelta(minutes=2)
        attempt = SoftwareDeploymentAttempt.objects.create(
            target=target, ordinal=1, request_id=uuid4(), outcome='inconclusive',
            dispatched_at=dispatch_at,
        )
        target.state = SoftwareDeploymentTarget.STATE_INCONCLUSIVE
        target.last_result_snapshot = {'job_status': AgentJob.STATUS_TIMED_OUT}
        target.save(update_fields=['state', 'last_result_snapshot'])
        InventorySnapshot.objects.create(machine=target.endpoint, hostname=target.hostname_snapshot,
            collected_at=dispatch_at + timedelta(seconds=1), received_at=now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': target.machine_id_snapshot},
            installed_software=[])

        self.assertFalse(_reconcile_inconclusive_inventory(target, now))
        target.refresh_from_db()
        attempt.refresh_from_db()
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target.reason_code, 'operator_intervention_required')
        self.assertTrue(target.last_result_snapshot['intervention_required'])
        self.assertEqual(attempt.reason_code, 'uninstall_absence_not_proven_by_generic_inventory')

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_retry_receipt_conflict_after_materialization_blocks_agent_pull(self):
        from datetime import timedelta
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentTarget

        campaign, target, run_round, now = self._running_campaign_fixture(7212)
        self.assertEqual(run_round(now=now, dry_run=False)['admitted'], 1)
        target.refresh_from_db()
        first_job = target.current_job
        agent = Client(HTTP_AUTHORIZATION='Bearer campaign-agent-token-7212')
        self.assertEqual(agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').status_code, 200)
        failure_output = {**first_job.payload, 'phase': 'download', 'verified': False, 'success': False,
            'error_code': 'SOFTWARE_DOWNLOAD_FAILED', 'exit_code': 1, 'reboot_pending': False,
            'evidence': {'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}}
        ack = agent.post(reverse('agent-jobs-result'), {
            'job_id': str(first_job.pk), 'machine_id': target.machine_id_snapshot, 'status': 'failed',
            'result': {'machine_id': target.machine_id_snapshot, 'output': failure_output,
                       'output_truncated': False, 'agent_version': '03c-d-test'},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='campaign-retry-late-conflict')
        self.assertEqual(ack.status_code, 200, ack.content)
        run_round(now=now + timedelta(minutes=1), dry_run=False)
        target.refresh_from_db()
        retry_at = target.next_retry_at
        endpoint = target.endpoint
        endpoint.last_seen_at = retry_at
        endpoint.status = AgentMachine.STATUS_ONLINE
        endpoint.save(update_fields=['last_seen_at', 'status'])
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
            collected_at=retry_at, received_at=retry_at,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version,
                'agent': {'capabilities': ['software_msi_install:1']}})
        scheduled = run_round(now=retry_at + timedelta(seconds=1), dry_run=False)
        target.refresh_from_db()
        self.assertEqual(scheduled['admitted'], 1, {**scheduled, 'target_state': target.state,
            'reason': target.reason_code, 'retry_at': target.next_retry_at.isoformat() if target.next_retry_at else None,
            'last_seen': target.endpoint.last_seen_at.isoformat() if target.endpoint.last_seen_at else None})
        target.refresh_from_db()
        retry_job = target.current_job
        self.assertEqual(retry_job.status, AgentJob.STATUS_QUEUED)
        receipt = AgentJobResultReceipt.objects.get(result_id='campaign-retry-late-conflict')
        receipt.conflict_count = 1
        receipt.save(update_fields=['conflict_count'])

        pulled = agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        self.assertEqual(pulled.status_code, 200, pulled.content)
        self.assertFalse(any(item.get('id') == str(retry_job.pk) for item in pulled.json()['jobs']))
        retry_job.refresh_from_db()
        self.assertEqual(retry_job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(retry_job.error_code, 'SOFTWARE_CAMPAIGN_RETRY_EVIDENCE_INVALID')

        run_round(now=retry_at + timedelta(minutes=2), dry_run=False)
        target.refresh_from_db()
        attempts = list(SoftwareDeploymentAttempt.objects.filter(target=target).order_by('ordinal'))
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target.reason_code, 'retry_evidence_no_longer_valid')
        self.assertEqual([item.outcome for item in attempts], ['inconclusive', 'inconclusive'])
        self.assertEqual(target.attempt_count, 1)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=False,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=True,
    )
    def test_campaign_dry_run_and_dispatch_flags_are_fail_closed(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import process_software_deployment_campaigns
        from django.utils import timezone
        package = self._approved_profile_package()
        endpoint = self._campaign_endpoint(3)
        now = timezone.now()
        campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot={'artifact_sha256': package.sha256, 'artifact_revision': package.artifact_revision,
                'profile_revision': package.execution_profile_revision, 'profile_sha256': package.execution_profile_sha256,
                'profile': package.execution_profile}, operation='install', operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='a' * 64, preflight_summary={}, scheduled_at=now,
            offline_deadline_at=now + timedelta(days=7), timezone_name='America/Sao_Paulo',
            concurrency_limit=1, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        target = SoftwareDeploymentTarget.objects.create(campaign=campaign, endpoint=endpoint,
            endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
            hostname_snapshot=endpoint.hostname, identity_snapshot={'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id},
            eligibility_snapshot={}, state=SoftwareDeploymentTarget.STATE_READY)
        result = process_software_deployment_campaigns(now=now)
        self.assertTrue(result['dry_run'])
        target.refresh_from_db()
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_READY)
        self.assertEqual(AgentJob.objects.count(), 0)
        # Explicitly disabling the campaign dispatch gate must never materialize.
        result = process_software_deployment_campaigns(now=now, dry_run=False)
        self.assertEqual(result['reason'], 'dispatch_disabled')
        self.assertEqual(AgentJob.objects.count(), 0)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY=25,
    )
    def test_campaign_admission_processes_1000_synthetic_targets_across_bounded_rounds(self):
        from datetime import timedelta
        from django.db.models import Count
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _package_snapshot, process_software_deployment_campaigns
        from django.utils import timezone
        from uuid import uuid4
        package = self._approved_profile_package()
        now = timezone.now()
        endpoints = [self._campaign_endpoint(i + 100, online=False) for i in range(1000)]
        for endpoint in endpoints[:3]:
            endpoint.status = AgentMachine.STATUS_ONLINE
            endpoint.last_seen_at = now
            endpoint.save(update_fields=['status', 'last_seen_at'])
            InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
                collected_at=now, received_at=now,
                raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['software_msi_install:1']}})
        campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot=_package_snapshot(package), operation='install', operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='b' * 64, preflight_summary={'waiting_online': 1000}, scheduled_at=now,
            offline_deadline_at=now + timedelta(days=7), timezone_name='America/Sao_Paulo',
            concurrency_limit=1, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        SoftwareDeploymentTarget.objects.bulk_create([SoftwareDeploymentTarget(
            campaign=campaign, endpoint=endpoint, endpoint_uuid_snapshot=endpoint.pk,
            machine_id_snapshot=endpoint.machine_id, hostname_snapshot=endpoint.hostname,
            identity_snapshot={'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id,
                               'hostname': endpoint.hostname}, eligibility_snapshot={},
            state=SoftwareDeploymentTarget.STATE_WAITING_ONLINE) for endpoint in endpoints])
        self.assertEqual(SoftwareDeploymentTarget.objects.filter(campaign=campaign).count(), 1000)
        for round_number in range(3):
            result = process_software_deployment_campaigns(now=now + timedelta(minutes=round_number), limit=25, dry_run=False)
            self.assertEqual(result['admitted'], 1, {**result, 'state_counts': list(SoftwareDeploymentTarget.objects.filter(campaign=campaign).values('state').annotate(n=Count('pk'))), 'blocked': list(SoftwareDeploymentTarget.objects.filter(campaign=campaign, state='blocked').values_list('reason_code', flat=True)[:5])})
            target = SoftwareDeploymentTarget.objects.filter(campaign=campaign, current_job__isnull=False).order_by('created_at').first()
            job = target.current_job
            job.status = AgentJob.STATUS_COMPLETED
            job.result = {'output': {'phase': 'verified', 'verified': True, 'success': True,
                                     'reboot_pending': False, 'evidence': {'installed': True}}}
            job.save(update_fields=['status', 'result', 'updated_at'])
        self.assertEqual(SoftwareDeploymentAttempt.objects.filter(target__campaign=campaign).count(), 3)
        self.assertEqual(SoftwareDeploymentTarget.objects.filter(campaign=campaign, state='succeeded').count(), 2)
        self.assertEqual(SoftwareDeploymentTarget.objects.filter(campaign=campaign, state='queued').count(), 1)

    def _running_campaign_fixture(self, suffix, *, operation='install'):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _package_snapshot, process_software_deployment_campaigns
        package = self._approved_profile_package()
        endpoint = self._campaign_endpoint(suffix)
        now = timezone.now()
        campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot=_package_snapshot(package), operation=operation, operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='c' * 64, preflight_summary={}, scheduled_at=now,
            offline_deadline_at=now + timedelta(days=7), timezone_name='America/Sao_Paulo',
            concurrency_limit=1, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        target = SoftwareDeploymentTarget.objects.create(
            campaign=campaign, endpoint=endpoint, endpoint_uuid_snapshot=endpoint.pk,
            machine_id_snapshot=endpoint.machine_id, hostname_snapshot=endpoint.hostname,
            identity_snapshot={'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id},
            eligibility_snapshot={}, state=SoftwareDeploymentTarget.STATE_READY,
        )
        return campaign, target, process_software_deployment_campaigns, now

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_campaign_pause_withdraws_only_queued_job_and_cancel_tracks_dispatched_job(self):
        from datetime import timedelta
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_operation_contract import SoftwareOperationBlocked, validate_software_operation_dispatch
        from agents.software_deployment_campaigns import change_software_campaign

        campaign, target, run_round, now = self._running_campaign_fixture(7101)
        self.assertEqual(run_round(now=now, dry_run=False)['admitted'], 1)
        target.refresh_from_db()
        queued_job = target.current_job
        self.assertEqual(queued_job.status, AgentJob.STATUS_QUEUED)
        validate_software_operation_dispatch(queued_job, endpoint=target.endpoint)
        with override_settings(NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=False):
            with self.assertRaises(SoftwareOperationBlocked) as blocked:
                validate_software_operation_dispatch(queued_job, endpoint=target.endpoint)
            self.assertEqual(blocked.exception.code, 'software_campaign_dispatch_not_authorized')
        change_software_campaign(self.operator, campaign.pk, 'pause', 'Pausa antes do despacho')
        queued_job.refresh_from_db()
        target.refresh_from_db()
        campaign.refresh_from_db()
        self.assertEqual(queued_job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_READY)
        self.assertEqual(campaign.state, SoftwareDeploymentCampaign.STATE_PAUSED)

        campaign2, target2, run_round2, now2 = self._running_campaign_fixture(7102)
        self.assertEqual(run_round2(now=now2, dry_run=False)['admitted'], 1)
        target2.refresh_from_db()
        sent_job = target2.current_job
        sent_job.status = AgentJob.STATUS_SENT
        sent_job.dispatched_at = now2
        sent_job.save(update_fields=['status', 'dispatched_at', 'updated_at'])
        change_software_campaign(self.operator, campaign2.pk, 'cancel', 'Cancelar novos despachos')
        campaign2.refresh_from_db()
        self.assertEqual(campaign2.state, SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED,
                         'A campanha não pode afirmar cancelamento efetivo após o envio ao agente.')
        self.assertEqual(sent_job.status, AgentJob.STATUS_SENT, 'Processo já enviado permanece em acompanhamento.')
        run_round2(now=now2 + timedelta(minutes=1), dry_run=False)
        campaign2.refresh_from_db()
        self.assertEqual(campaign2.state, SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED)
        sent_job.status = AgentJob.STATUS_COMPLETED
        sent_job.result = {'output': {'phase': 'verified', 'verified': True, 'success': True,
                                      'reboot_pending': False, 'evidence': {'installed': True}}}
        sent_job.save(update_fields=['status', 'result', 'updated_at'])
        run_round2(now=now2 + timedelta(minutes=2), dry_run=False)
        campaign2.refresh_from_db()
        target2.refresh_from_db()
        self.assertEqual(campaign2.state, SoftwareDeploymentCampaign.STATE_CANCELLED)
        self.assertEqual(target2.state, SoftwareDeploymentTarget.STATE_SUCCEEDED)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_campaign_retries_only_definite_pre_execution_download_failure(self):
        from datetime import timedelta
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentTarget

        campaign, target, run_round, now = self._running_campaign_fixture(7103)
        self.assertEqual(run_round(now=now, dry_run=False)['admitted'], 1)
        target.refresh_from_db()
        job = target.current_job
        agent = Client(HTTP_AUTHORIZATION=f'Bearer campaign-agent-token-7103')
        self.assertEqual(agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').status_code, 200)
        operation_payload = job.payload
        failure_output = {**operation_payload, 'phase': 'download', 'verified': False, 'success': False,
            'error_code': 'SOFTWARE_DOWNLOAD_FAILED', 'exit_code': 1, 'reboot_pending': False,
            'evidence': {'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}}
        failure = {'job_id': str(job.pk), 'machine_id': target.machine_id_snapshot, 'status': 'failed',
            'result': {'machine_id': target.machine_id_snapshot, 'output': failure_output,
                       'output_truncated': False, 'agent_version': '03c-d-test'}}
        ack = agent.post(reverse('agent-jobs-result'), failure, content_type='application/json',
                         HTTP_IDEMPOTENCY_KEY='campaign-retry-proof-7103')
        self.assertEqual(ack.status_code, 200, ack.content)
        run_round(now=now + timedelta(minutes=1), dry_run=False)
        target.refresh_from_db()
        attempt = SoftwareDeploymentAttempt.objects.get(target=target, ordinal=1)
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_RETRY_WAIT)
        self.assertEqual(target.retry_count, 1)
        self.assertEqual(attempt.outcome, 'retry_scheduled')
        self.assertEqual((attempt.retry_after - (now + timedelta(minutes=1))).total_seconds(), 15 * 60)
        run_round(now=now + timedelta(minutes=2), dry_run=False)
        target.refresh_from_db()
        self.assertEqual(target.attempt_count, 1, 'Retry must wait for its configured backoff.')
        endpoint = target.endpoint
        endpoint.last_seen_at = now + timedelta(minutes=16)
        endpoint.save(update_fields=['last_seen_at'])
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
            collected_at=endpoint.last_seen_at, received_at=endpoint.last_seen_at,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['software_msi_install:1']}})
        run_round(now=now + timedelta(minutes=16), dry_run=False)
        target.refresh_from_db()
        self.assertEqual(target.attempt_count, 1,
                         'Creating the retry job does not count until the agent actually pulls it.')
        self.assertEqual(target.retry_count, 1)
        self.assertEqual(target.attempts.count(), 2)
        retry_agent = Client(HTTP_AUTHORIZATION='Bearer campaign-agent-token-7103')
        self.assertEqual(len(retry_agent.get(reverse('agent-jobs-pull'),
            HTTP_X_NIGHTOWL_JOB_PROTOCOL='2').json()['jobs']), 1)
        run_round(now=now + timedelta(minutes=17), dry_run=False)
        target.refresh_from_db()
        self.assertEqual(target.attempt_count, 2)

        campaign3, target3, run_round3, now3 = self._running_campaign_fixture(7110)
        self.assertEqual(run_round3(now=now3, dry_run=False)['admitted'], 1)
        target3.refresh_from_db()
        conflict_job = target3.current_job
        agent3 = Client(HTTP_AUTHORIZATION='Bearer campaign-agent-token-7110')
        agent3.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        conflict_output = {**conflict_job.payload, 'phase': 'download', 'verified': False, 'success': False,
            'error_code': 'SOFTWARE_DOWNLOAD_FAILED', 'exit_code': 1, 'reboot_pending': False,
            'evidence': {'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}}
        conflict_ack = agent3.post(reverse('agent-jobs-result'), {
            'job_id': str(conflict_job.pk), 'machine_id': target3.machine_id_snapshot, 'status': 'failed',
            'result': {'machine_id': target3.machine_id_snapshot, 'output': conflict_output,
                       'output_truncated': False, 'agent_version': '03c-d-test'},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='campaign-retry-proof-conflict')
        self.assertEqual(conflict_ack.status_code, 200, conflict_ack.content)
        receipt = AgentJobResultReceipt.objects.get(result_id='campaign-retry-proof-conflict')
        receipt.conflict_count = 1
        receipt.save(update_fields=['conflict_count'])
        run_round3(now=now3 + timedelta(minutes=16), dry_run=False)
        target3.refresh_from_db()
        self.assertEqual(target3.state, SoftwareDeploymentTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target3.attempt_count, 1)
        self.assertEqual(target3.retry_count, 0)

        campaign4, target4, run_round4, now4 = self._running_campaign_fixture(7112)
        self.assertEqual(run_round4(now=now4, dry_run=False)['admitted'], 1)
        target4.refresh_from_db()
        scheduled_job = target4.current_job
        agent4 = Client(HTTP_AUTHORIZATION='Bearer campaign-agent-token-7112')
        agent4.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        scheduled_output = {**scheduled_job.payload, 'phase': 'download', 'verified': False, 'success': False,
            'error_code': 'SOFTWARE_DOWNLOAD_FAILED', 'exit_code': 1, 'reboot_pending': False,
            'evidence': {'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}}
        scheduled_ack = agent4.post(reverse('agent-jobs-result'), {
            'job_id': str(scheduled_job.pk), 'machine_id': target4.machine_id_snapshot, 'status': 'failed',
            'result': {'machine_id': target4.machine_id_snapshot, 'output': scheduled_output,
                       'output_truncated': False, 'agent_version': '03c-d-test'},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='campaign-retry-proof-recheck')
        self.assertEqual(scheduled_ack.status_code, 200, scheduled_ack.content)
        run_round4(now=now4 + timedelta(minutes=1), dry_run=False)
        target4.refresh_from_db()
        self.assertEqual(target4.state, SoftwareDeploymentTarget.STATE_RETRY_WAIT)
        recheck = AgentJobResultReceipt.objects.get(result_id='campaign-retry-proof-recheck')
        recheck.conflict_count = 1
        recheck.save(update_fields=['conflict_count'])
        endpoint4 = target4.endpoint
        endpoint4.last_seen_at = target4.next_retry_at
        endpoint4.save(update_fields=['last_seen_at'])
        InventorySnapshot.objects.create(machine=endpoint4, hostname=endpoint4.hostname,
            collected_at=endpoint4.last_seen_at, received_at=endpoint4.last_seen_at,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint4.machine_id,
                         'agent_version': endpoint4.agent_version,
                         'agent': {'capabilities': ['software_msi_install:1']}})
        run_round4(now=target4.next_retry_at + timedelta(seconds=1), dry_run=False)
        target4.refresh_from_db()
        self.assertEqual(target4.state, SoftwareDeploymentTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target4.reason_code, 'retry_evidence_no_longer_valid')
        self.assertEqual(target4.attempt_count, 1)
        self.assertEqual(target4.attempts.count(), 1,
                         'A conflicting receipt invalidates the scheduled retry before any new job is created.')

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_pause_of_materialized_retry_preserves_backoff_and_does_not_consume_execution_attempt(self):
        from datetime import timedelta
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import change_software_campaign

        campaign, target, run_round, now = self._running_campaign_fixture(7111)
        self.assertEqual(run_round(now=now, dry_run=False)['admitted'], 1)
        target.refresh_from_db()
        first_job = target.current_job
        agent = Client(HTTP_AUTHORIZATION='Bearer campaign-agent-token-7111')
        agent.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
        output = {**first_job.payload, 'phase': 'download', 'verified': False, 'success': False,
            'error_code': 'SOFTWARE_DOWNLOAD_FAILED', 'exit_code': 1, 'reboot_pending': False,
            'evidence': {'method': 'msi_product_code', 'product_code': '', 'version': '', 'installed': False}}
        ack = agent.post(reverse('agent-jobs-result'), {
            'job_id': str(first_job.pk), 'machine_id': target.machine_id_snapshot, 'status': 'failed',
            'result': {'machine_id': target.machine_id_snapshot, 'output': output,
                       'output_truncated': False, 'agent_version': '03c-d-test'},
        }, content_type='application/json', HTTP_IDEMPOTENCY_KEY='campaign-pause-retry-first')
        self.assertEqual(ack.status_code, 200, ack.content)
        run_round(now=now + timedelta(minutes=1), dry_run=False)
        target.refresh_from_db()
        original_retry_at = target.next_retry_at
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_RETRY_WAIT)
        self.assertEqual(target.retry_count, 1)
        self.assertEqual(target.attempt_count, 1)

        endpoint = target.endpoint
        endpoint.last_seen_at = original_retry_at
        endpoint.status = AgentMachine.STATUS_ONLINE
        endpoint.save(update_fields=['last_seen_at', 'status'])
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
            collected_at=original_retry_at, received_at=original_retry_at,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                         'agent_version': endpoint.agent_version,
                         'agent': {'capabilities': ['software_msi_install:1']}})
        self.assertEqual(run_round(now=original_retry_at + timedelta(seconds=1), dry_run=False)['admitted'], 1)
        target.refresh_from_db()
        queued_retry_job = target.current_job
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_QUEUED)
        self.assertEqual(target.attempt_count, 1, 'Job materialization must not count as an execution.')
        change_software_campaign(self.operator, campaign.pk, 'pause', 'Pause retry before agent pull')
        queued_retry_job.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(queued_retry_job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_RETRY_WAIT)
        self.assertEqual(target.next_retry_at, original_retry_at)
        self.assertEqual(target.retry_count, 1)
        self.assertEqual(target.attempt_count, 1)

        change_software_campaign(self.operator, campaign.pk, 'resume', 'Resume after preserving backoff')
        target.refresh_from_db()
        self.assertEqual(target.state, SoftwareDeploymentTarget.STATE_RETRY_WAIT)
        self.assertEqual(target.next_retry_at, original_retry_at)
        self.assertEqual(run_round(now=original_retry_at - timedelta(seconds=1), dry_run=False)['admitted'], 0)
        self.assertEqual(run_round(now=original_retry_at + timedelta(minutes=1), dry_run=False)['admitted'], 1)
        target.refresh_from_db()
        self.assertEqual(target.attempt_count, 1)
        self.assertEqual(target.attempts.count(), 3,
                         'Materialized retries remain in immutable history, separate from dispatched attempts.')

        campaign2, target2, run_round2, now2 = self._running_campaign_fixture(7104)
        self.assertEqual(run_round2(now=now2, dry_run=False)['admitted'], 1)
        target2.refresh_from_db()
        timeout_job = target2.current_job
        timeout_job.status = AgentJob.STATUS_TIMED_OUT
        timeout_job.save(update_fields=['status', 'updated_at'])
        run_round2(now=now2 + timedelta(minutes=1), dry_run=False)
        target2.refresh_from_db()
        self.assertEqual(target2.state, SoftwareDeploymentTarget.STATE_INCONCLUSIVE)
        self.assertEqual(target2.retry_count, 0)
        self.assertEqual(target2.attempts.count(), 1)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_campaign_revalidates_package_revocation_and_expires_offline_target(self):
        from datetime import timedelta
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _package_snapshot, process_software_deployment_campaigns
        from uuid import uuid4

        package = self._approved_profile_package()
        online = self._campaign_endpoint(7105)
        now = timezone.now()
        campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot=_package_snapshot(package), operation='install', operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='d' * 64, preflight_summary={}, scheduled_at=now,
            offline_deadline_at=now + timedelta(days=7), timezone_name='America/Sao_Paulo',
            concurrency_limit=1, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        revoked_target = SoftwareDeploymentTarget.objects.create(
            campaign=campaign, endpoint=online, endpoint_uuid_snapshot=online.pk,
            machine_id_snapshot=online.machine_id, hostname_snapshot=online.hostname,
            identity_snapshot={'endpoint_uuid': str(online.pk), 'machine_id': online.machine_id},
            eligibility_snapshot={}, state=SoftwareDeploymentTarget.STATE_READY,
        )
        package.approval_status = SoftwarePackageRecord.STATUS_REVOKED
        package.save(update_fields=['approval_status', 'updated_at'])
        process_software_deployment_campaigns(now=now, dry_run=False)
        revoked_target.refresh_from_db()
        self.assertEqual(revoked_target.state, SoftwareDeploymentTarget.STATE_BLOCKED)
        self.assertEqual(AgentJob.objects.filter(endpoint=online, job_type=AgentJob.TYPE_INSTALL_SOFTWARE).count(), 0)

        offline_campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot={}, operation='install', operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='e' * 64, preflight_summary={}, scheduled_at=now,
            offline_deadline_at=now - timedelta(seconds=1), timezone_name='America/Sao_Paulo',
            concurrency_limit=1, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        offline = self._campaign_endpoint(7106, online=False)
        offline_target = SoftwareDeploymentTarget.objects.create(
            campaign=offline_campaign, endpoint=offline, endpoint_uuid_snapshot=offline.pk,
            machine_id_snapshot=offline.machine_id, hostname_snapshot=offline.hostname,
            identity_snapshot={'endpoint_uuid': str(offline.pk), 'machine_id': offline.machine_id},
            eligibility_snapshot={}, state=SoftwareDeploymentTarget.STATE_WAITING_ONLINE,
        )
        process_software_deployment_campaigns(now=now, dry_run=False)
        offline_target.refresh_from_db()
        self.assertEqual(offline_target.state, SoftwareDeploymentTarget.STATE_EXPIRED)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_future_campaign_is_scheduled_and_does_not_materialize_early(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentCampaign
        from agents.software_deployment_campaigns import process_software_deployment_campaigns

        package = self._approved_profile_package()
        endpoint = self._campaign_endpoint(7107)
        scheduled = timezone.now() + timedelta(days=1)
        body = {'package_id': str(package.pk), 'operation': 'install',
                'endpoint_ids': [str(endpoint.pk)], 'scheduled_at': scheduled.isoformat(),
                'timezone': 'America/Sao_Paulo', 'concurrency_limit': 1}
        preview = self.client.post(reverse('software-campaign-preview'), json.dumps(body), content_type='application/json')
        self.assertEqual(preview.status_code, 200, preview.content)
        create_body = {**body, 'request_id': str(uuid4()), 'confirmation': True,
                       'reason': 'Teste de agendamento futuro', 'preflight_token': preview.json()['preflight_token'],
                       'preflight_snapshot_sha256': preview.json()['preflight_snapshot_sha256']}
        created = self.client.post(reverse('software-campaign-create'), json.dumps(create_body), content_type='application/json')
        self.assertEqual(created.status_code, 201, created.content)
        campaign = SoftwareDeploymentCampaign.objects.get(pk=created.json()['campaign']['id'])
        self.assertEqual(campaign.state, SoftwareDeploymentCampaign.STATE_SCHEDULED)
        result = process_software_deployment_campaigns(now=timezone.now(), dry_run=False)
        self.assertEqual(result['admitted'], 0)
        self.assertEqual(AgentJob.objects.count(), 0)

    @override_settings(
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY=1,
        NIGHTOWL_SOFTWARE_DEPLOYMENT_DEFAULT_CONCURRENCY=1,
        NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
    )
    def test_campaign_global_limit_counts_individually_created_software_jobs(self):
        from uuid import uuid4
        from agents.software_operation_contract import create_software_operation_job
        package = self._approved_profile_package()
        individual_endpoint = self._campaign_endpoint(7108)
        create_software_operation_job(self.operator, individual_endpoint.pk, package.pk, 'install', uuid4())

        campaign, target, run_round, now = self._running_campaign_fixture(7109)
        result = run_round(now=now, dry_run=False)
        target.refresh_from_db()
        self.assertEqual(result['admitted'], 0)
        self.assertEqual(target.state, 'ready')
        self.assertEqual(AgentJob.objects.filter(job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
                                                 status__in=[AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT,
                                                             AgentJob.STATUS_RUNNING]).count(), 1)


@skipUnless(connection.vendor == 'postgresql', 'Row-lock concurrency requires the PostgreSQL CI gate.')
class SoftwarePackageConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='nightowl-package-concurrency-')
        self.settings_override = override_settings(
            NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT=Path(self.temp.name) / 'private-store',
            NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_CONFIGURED=True,
            NIGHTOWL_SOFTWARE_PACKAGE_MAX_UPLOAD_BYTES=1024 * 1024,
            MEDIA_ROOT=Path(self.temp.name) / 'public-media', STATIC_ROOT=Path(self.temp.name) / 'public-static',
        )
        self.settings_override.enable()
        self.operator = get_user_model().objects.create_superuser('package-race-admin')
        client = Client()
        client.force_login(self.operator)
        response = client.post(reverse('software-package-create'), {
            'friendly_name': 'Concurrent installer',
            'file': SimpleUploadedFile('base.msi', msi_bytes()),
        })
        self.assertEqual(response.status_code, 201, response.content)
        self.package_id = response.json()['item']['id']

    def tearDown(self):
        self.settings_override.disable()
        self.temp.cleanup()

    def test_two_replacements_with_same_revision_are_serialized_and_one_is_rejected_stale(self):
        gate = Barrier(2)

        def replace(name, content):
            close_old_connections()
            try:
                client = Client()
                client.force_login(self.operator)
                gate.wait(timeout=10)
                return client.post(reverse('software-package-replace', kwargs={'pk': self.package_id}), {
                    'revision': 1, 'reason': 'Concurrent replacement test',
                    'file': SimpleUploadedFile(name, content),
                }).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(replace, 'a.exe', exe_bytes()), pool.submit(replace, 'b.msi', msi_bytes())]
            statuses = sorted(future.result(timeout=40) for future in futures)
        self.assertEqual(statuses, [200, 409])
        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        self.assertEqual(package.revision, 2)
        self.assertIn(package.package_type, {'msi', 'exe'})
        self.assertEqual(AuditEvent.objects.filter(event_type='software_package.artifact_replaced').count(), 1)
        file_path = Path(self.temp.name) / 'private-store' / package.artifact_key
        self.assertTrue(file_path.is_file())
        self.assertEqual(hashlib.sha256(file_path.read_bytes()).hexdigest(), package.sha256)

    def test_concurrent_profile_saves_with_same_revision_commit_only_one_snapshot(self):
        gate = Barrier(2)

        def save_profile():
            close_old_connections()
            try:
                client = Client()
                client.force_login(self.operator)
                gate.wait(timeout=10)
                return client.post(reverse('software-package-profile', kwargs={'pk': self.package_id}),
                    data=json.dumps({'revision': 1, 'reason': 'Concurrent profile review',
                                     'execution_profile': valid_msi_profile()}),
                    content_type='application/json').status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = sorted(future.result(timeout=40) for future in [pool.submit(save_profile), pool.submit(save_profile)])
        self.assertEqual(statuses, [200, 409])
        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        self.assertEqual(package.revision, 2)
        self.assertEqual(package.execution_profile_revision, 1)
        self.assertEqual(AuditEvent.objects.filter(event_type='software_package.profile_updated').count(), 1)

    def test_concurrent_same_request_id_materializes_exactly_one_software_job(self):
        from uuid import uuid4
        from agents.software_operation_contract import create_software_operation_job

        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        self.assertEqual(self._client_post_package_action('software-package-approve', package, {
            'revision': package.revision, 'reason': 'Concurrent operation test',
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile', package, {
            'revision': package.revision, 'reason': 'Concurrent operation test',
            'execution_profile': valid_msi_profile(),
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile-approve', package, {
            'revision': package.revision, 'reason': 'Concurrent operation test',
        }).status_code, 200)

        token = 'synthetic-software-concurrency-token'
        endpoint = AgentMachine.objects.create(
            hostname='SOFTWARE-CONCURRENT', machine_id='software-concurrent-machine',
            agent_token_hash=hash_agent_token(token), status=AgentMachine.STATUS_ONLINE,
            last_seen_at=timezone.now(), agent_version='03c-b1-test',
        )
        InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            received_at=timezone.now(), raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version,
                'agent': {'capabilities': ['software_msi_install:1']},
            },
        )
        request_id = str(uuid4())
        barrier = Barrier(2)

        def materialize():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                operator = get_user_model().objects.get(pk=self.operator.pk)
                operation, created = create_software_operation_job(
                    operator, endpoint.pk, package.pk, 'install', request_id,
                )
                return str(operation.pk), operation.job_id, created
            finally:
                close_old_connections()

        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result(timeout=45) for future in [
                    pool.submit(materialize), pool.submit(materialize),
                ]]
        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual(results[0][1], results[1][1])
        self.assertEqual(sorted(item[2] for item in results), [False, True])
        self.assertEqual(SoftwarePackageOperation.objects.filter(request_id=request_id).count(), 1)
        self.assertEqual(AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_INSTALL_SOFTWARE).count(), 1)

    def test_concurrent_exe_materialization_uses_exe_capability_and_operation_timeout(self):
        from uuid import uuid4
        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        # The endpoint consumes multipart uploads; use a fresh request with the replacement artifact.
        client = Client()
        client.force_login(self.operator)
        response = client.post(reverse('software-package-replace', kwargs={'pk': package.pk}), {
            'revision': package.revision, 'reason': 'Replace MSI fixture with synthetic EXE',
            'file': SimpleUploadedFile('synthetic.exe', exe_bytes()),
        })
        self.assertEqual(response.status_code, 200, response.content)
        package.refresh_from_db()
        self.assertEqual(package.package_type, SoftwarePackageRecord.TYPE_EXE)
        self.assertEqual(self._client_post_package_action('software-package-approve', package, {
            'revision': package.revision, 'reason': 'Approve synthetic EXE fixture',
        }).status_code, 200)
        package.refresh_from_db()
        profile = {
            'schema_version': 2,
            'install': {
                'method': 'exe', 'arguments': ['/quiet'], 'timeout_seconds': 90,
                'accepted_exit_codes': [0], 'reboot_exit_codes': [],
            },
            'update': None, 'uninstall': None,
            'detection': {
                'method': 'registry_value', 'hive': 'HKLM', 'view': 'registry64',
                'key': r'SOFTWARE\Vendor\Concurrent', 'value_name': 'DisplayVersion',
            },
            'expected_version': '2.0.0', 'reboot_behavior': 'report_only',
        }
        self.assertEqual(self._client_post_package_action('software-package-profile', package, {
            'revision': package.revision, 'reason': 'Configure install-only EXE operation',
            'execution_profile': profile,
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile-approve', package, {
            'revision': package.revision, 'reason': 'Approve install-only EXE operation',
        }).status_code, 200)

        token = 'synthetic-exe-concurrency-token'
        endpoint = AgentMachine.objects.create(
            hostname='SOFTWARE-EXE-CONCURRENT', machine_id='software-exe-concurrent-machine',
            agent_token_hash=hash_agent_token(token), status=AgentMachine.STATUS_ONLINE,
            last_seen_at=timezone.now(), agent_version='03c-c-test',
        )
        InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(),
            received_at=timezone.now(), raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version,
                'agent': {'capabilities': ['software_exe_install:1']},
            },
        )
        request_id = str(uuid4())
        barrier = Barrier(2)

        def materialize():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                operator = get_user_model().objects.get(pk=self.operator.pk)
                operation, created = create_software_operation_job(
                    operator, endpoint.pk, package.pk, 'install', request_id,
                )
                return str(operation.pk), operation.job_id, created
            finally:
                close_old_connections()

        with override_settings(NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = [future.result(timeout=45) for future in [
                    pool.submit(materialize), pool.submit(materialize),
                ]]
        self.assertEqual(results[0][:2], results[1][:2])
        self.assertEqual(sorted(item[2] for item in results), [False, True])
        self.assertEqual(SoftwarePackageOperation.objects.filter(request_id=request_id).count(), 1)
        job = AgentJob.objects.get(pk=results[0][1])
        self.assertEqual(job.timeout_seconds, 90)
        self.assertEqual(job.payload['operation'], 'install')

    def test_concurrent_campaign_rounds_admit_only_one_job_for_single_target(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentAttempt, SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _package_snapshot, process_software_deployment_campaigns

        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        self.assertEqual(self._client_post_package_action('software-package-approve', package, {
            'revision': package.revision, 'reason': 'Campaign scheduler concurrency fixture',
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile', package, {
            'revision': package.revision, 'reason': 'Campaign scheduler concurrency fixture',
            'execution_profile': valid_msi_profile(),
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile-approve', package, {
            'revision': package.revision, 'reason': 'Campaign scheduler concurrency fixture',
        }).status_code, 200)
        package.refresh_from_db()

        endpoint = AgentMachine.objects.create(
            hostname='SOFTWARE-CAMPAIGN-RACE', machine_id='software-campaign-race-machine',
            agent_token_hash=hash_agent_token('campaign-scheduler-race-token'), status=AgentMachine.STATUS_ONLINE,
            last_seen_at=timezone.now(), agent_version='03c-d-concurrency-test',
        )
        InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
            collected_at=timezone.now(), received_at=timezone.now(), raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['software_msi_install:1']},
            })
        now = timezone.now()
        campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot=_package_snapshot(package), operation='install', operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='f' * 64, preflight_summary={}, scheduled_at=now,
            offline_deadline_at=now + timedelta(days=7), timezone_name='America/Sao_Paulo',
            concurrency_limit=5, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        SoftwareDeploymentTarget.objects.create(campaign=campaign, endpoint=endpoint,
            endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
            hostname_snapshot=endpoint.hostname, identity_snapshot={'endpoint_uuid': str(endpoint.pk),
                'machine_id': endpoint.machine_id}, eligibility_snapshot={}, state='ready')
        gate = Barrier(2)

        def run():
            close_old_connections()
            try:
                gate.wait(timeout=10)
                return process_software_deployment_campaigns(now=now, dry_run=False)['admitted']
            finally:
                close_old_connections()

        with override_settings(
            NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY=25,
            NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                admitted = [future.result(timeout=45) for future in [pool.submit(run), pool.submit(run)]]
        self.assertEqual(sum(admitted), 1)
        self.assertEqual(SoftwareDeploymentAttempt.objects.filter(target__campaign=campaign).count(), 1)
        self.assertEqual(AgentJob.objects.filter(endpoint=endpoint, job_type=AgentJob.TYPE_INSTALL_SOFTWARE).count(), 1)

    def test_campaign_and_individual_job_race_respects_one_global_slot(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import _package_snapshot, process_software_deployment_campaigns

        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        self.assertEqual(self._client_post_package_action('software-package-approve', package, {
            'revision': package.revision, 'reason': 'Global capacity race fixture',
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile', package, {
            'revision': package.revision, 'reason': 'Global capacity race fixture',
            'execution_profile': valid_msi_profile(),
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile-approve', package, {
            'revision': package.revision, 'reason': 'Global capacity race fixture',
        }).status_code, 200)
        package.refresh_from_db()

        endpoints = []
        for suffix in ('campaign', 'individual'):
            endpoint = AgentMachine.objects.create(
                hostname='SOFTWARE-GLOBAL-' + suffix.upper(), machine_id='software-global-' + suffix,
                agent_token_hash=hash_agent_token('global-capacity-' + suffix), status=AgentMachine.STATUS_ONLINE,
                last_seen_at=timezone.now(), agent_version='03c-d-global-race',
            )
            InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
                collected_at=timezone.now(), received_at=timezone.now(), raw_payload={
                    'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version, 'agent': {'capabilities': ['software_msi_install:1']},
                })
            endpoints.append(endpoint)
        campaign_endpoint, individual_endpoint = endpoints
        now = timezone.now()
        campaign = SoftwareDeploymentCampaign.objects.create(
            request_id=uuid4(), state='running', package=package,
            package_snapshot=_package_snapshot(package), operation='install', operator=self.operator,
            operator_snapshot={'id': str(self.operator.pk)}, authorization='agents.execute_softwarepackageoperation',
            target_selection_hash='g' * 64, preflight_summary={}, scheduled_at=now,
            offline_deadline_at=now + timedelta(days=7), timezone_name='America/Sao_Paulo',
            concurrency_limit=1, admission_limit=25, max_additional_retries=3,
            retry_delays_seconds=[900, 3600, 14400],
        )
        SoftwareDeploymentTarget.objects.create(campaign=campaign, endpoint=campaign_endpoint,
            endpoint_uuid_snapshot=campaign_endpoint.pk, machine_id_snapshot=campaign_endpoint.machine_id,
            hostname_snapshot=campaign_endpoint.hostname, identity_snapshot={'endpoint_uuid': str(campaign_endpoint.pk),
                'machine_id': campaign_endpoint.machine_id}, eligibility_snapshot={}, state='ready')
        gate = Barrier(2)

        def create_individual():
            close_old_connections()
            try:
                operator = get_user_model().objects.get(pk=self.operator.pk)
                gate.wait(timeout=10)
                try:
                    create_software_operation_job(operator, individual_endpoint.pk, package.pk, 'install', uuid4())
                    return 'created'
                except SoftwareOperationBlocked as exc:
                    if exc.code == 'software_operation_global_capacity_reached':
                        return 'blocked'
                    raise
            finally:
                close_old_connections()

        def run_campaign():
            close_old_connections()
            try:
                gate.wait(timeout=10)
                return process_software_deployment_campaigns(now=now, dry_run=False)['admitted']
            finally:
                close_old_connections()

        with override_settings(
            NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY=1,
            NIGHTOWL_SOFTWARE_DEPLOYMENT_DEFAULT_CONCURRENCY=1,
            NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
        ):
            with ThreadPoolExecutor(max_workers=2) as pool:
                individual_future = pool.submit(create_individual)
                campaign_future = pool.submit(run_campaign)
                individual_result = individual_future.result(timeout=45)
                campaign_admitted = campaign_future.result(timeout=45)
        self.assertIn(individual_result, {'created', 'blocked'})
        self.assertEqual(int(individual_result == 'created') + campaign_admitted, 1)
        self.assertEqual(AgentJob.objects.filter(job_type=AgentJob.TYPE_INSTALL_SOFTWARE,
            status__in=[AgentJob.STATUS_QUEUED, AgentJob.STATUS_SENT, AgentJob.STATUS_RUNNING]).count(), 1)

    def test_postgres_pull_pause_cancel_and_scheduler_races_preserve_dispatch_boundary(self):
        from datetime import timedelta
        from uuid import uuid4
        from agents.models import SoftwareDeploymentCampaign, SoftwareDeploymentTarget
        from agents.software_deployment_campaigns import (
            _package_snapshot, change_software_campaign, process_software_deployment_campaigns,
        )

        package = SoftwarePackageRecord.objects.get(pk=self.package_id)
        self.assertEqual(self._client_post_package_action('software-package-approve', package, {
            'revision': package.revision, 'reason': 'Dispatch race fixture',
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile', package, {
            'revision': package.revision, 'reason': 'Dispatch race fixture',
            'execution_profile': valid_msi_profile(),
        }).status_code, 200)
        package.refresh_from_db()
        self.assertEqual(self._client_post_package_action('software-package-profile-approve', package, {
            'revision': package.revision, 'reason': 'Dispatch race fixture',
        }).status_code, 200)
        package.refresh_from_db()

        for offset, action in enumerate(('pause', 'cancel'), start=1):
            endpoint = AgentMachine.objects.create(
                hostname=f'SOFTWARE-DISPATCH-RACE-{action.upper()}',
                machine_id=f'software-dispatch-race-{action}',
                agent_token_hash=hash_agent_token(f'dispatch-race-{action}'),
                status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(), agent_version='03c-d-race',
            )
            InventorySnapshot.objects.create(machine=endpoint, hostname=endpoint.hostname,
                collected_at=timezone.now(), received_at=timezone.now(), raw_payload={
                    'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version,
                    'agent': {'capabilities': ['software_msi_install:1']},
                })
            now = timezone.now()
            campaign = SoftwareDeploymentCampaign.objects.create(
                request_id=uuid4(), state='running', package=package,
                package_snapshot=_package_snapshot(package), operation='install', operator=self.operator,
                operator_snapshot={'id': str(self.operator.pk)},
                authorization='agents.execute_softwarepackageoperation', target_selection_hash=str(offset) * 64,
                preflight_summary={}, scheduled_at=now, offline_deadline_at=now + timedelta(days=7),
                timezone_name='America/Sao_Paulo', concurrency_limit=1, admission_limit=25,
                max_additional_retries=3, retry_delays_seconds=[900, 3600, 14400],
            )
            target = SoftwareDeploymentTarget.objects.create(
                campaign=campaign, endpoint=endpoint, endpoint_uuid_snapshot=endpoint.pk,
                machine_id_snapshot=endpoint.machine_id, hostname_snapshot=endpoint.hostname,
                identity_snapshot={'endpoint_uuid': str(endpoint.pk), 'machine_id': endpoint.machine_id},
                eligibility_snapshot={'publisher_policy_snapshot': {'mode': 'legacy'}}, state='ready',
            )
            with override_settings(
                NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_ENABLED=True,
                NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DISPATCH_ENABLED=True,
                NIGHTOWL_SOFTWARE_DEPLOYMENT_CAMPAIGNS_DRY_RUN=False,
                NIGHTOWL_SOFTWARE_DEPLOYMENT_GLOBAL_CONCURRENCY=25,
                NIGHTOWL_SOFTWARE_OPERATION_DISPATCH_ENABLED=True,
            ):
                self.assertEqual(process_software_deployment_campaigns(now=now, dry_run=False)['admitted'], 1)
                target.refresh_from_db()
                job_id = target.current_job_id
                gate = Barrier(3)

                def pull():
                    close_old_connections()
                    try:
                        gate.wait(timeout=10)
                        client = Client(HTTP_AUTHORIZATION=f'Bearer dispatch-race-{action}')
                        response = client.get(reverse('agent-jobs-pull'), HTTP_X_NIGHTOWL_JOB_PROTOCOL='2')
                        return response.status_code, response.json()
                    finally:
                        close_old_connections()

                def control():
                    close_old_connections()
                    try:
                        gate.wait(timeout=10)
                        operator = get_user_model().objects.get(pk=self.operator.pk)
                        change_software_campaign(operator, campaign.pk, action, f'Concurrent {action}')
                        return True
                    finally:
                        close_old_connections()

                def scheduler():
                    close_old_connections()
                    try:
                        gate.wait(timeout=10)
                        return process_software_deployment_campaigns(now=now, dry_run=False)['admitted']
                    finally:
                        close_old_connections()

                with ThreadPoolExecutor(max_workers=3) as pool:
                    futures = [pool.submit(pull), pool.submit(control), pool.submit(scheduler)]
                    pull_result = futures[0].result(timeout=45)
                    self.assertTrue(futures[1].result(timeout=45))
                    self.assertEqual(futures[2].result(timeout=45), 0)
                process_software_deployment_campaigns(now=timezone.now(), dry_run=False)

            job = AgentJob.objects.get(pk=job_id)
            target.refresh_from_db()
            campaign.refresh_from_db()
            self.assertIn(job.status, {AgentJob.STATUS_CANCELLED, AgentJob.STATUS_SENT})
            self.assertNotEqual(job.status, AgentJob.STATUS_QUEUED)
            if job.status == AgentJob.STATUS_SENT:
                self.assertEqual(len(pull_result[1].get('jobs', [])), 1)
                self.assertEqual(target.attempt_count, 1)
                client = Client(HTTP_AUTHORIZATION=f'Bearer dispatch-race-{action}')
                profile = client.get(reverse('agent-software-operation-profile', kwargs={'job_id': job.pk}))
                if profile.status_code != 200:
                    from agents.software_operation_contract import validate_software_operation_profile
                    try:
                        validate_software_operation_profile(endpoint, job.pk)
                    except Exception as exc:
                        code = getattr(exc, 'code', type(exc).__name__)
                    else:
                        code = 'profile_view_rejected_without_contract_error'
                    self.fail(f'Already-dispatched campaign job lost profile access after {action}: '
                              f'{code}; campaign={campaign.state}; target={target.state}; job={job.status}; '
                              f'dispatched_at={job.dispatched_at}; response={profile.content!r}')
                self.assertEqual(campaign.state, SoftwareDeploymentCampaign.STATE_PAUSED if action == 'pause'
                                 else SoftwareDeploymentCampaign.STATE_CANCEL_REQUESTED)
            else:
                self.assertEqual(target.attempt_count, 0)
                expected_cancel = ('SOFTWARE_CAMPAIGN_PAUSED' if action == 'pause'
                                   else 'SOFTWARE_CAMPAIGN_CANCELLED')
                self.assertEqual(job.error_code, expected_cancel,
                                 'An operator pause/cancel must not be recorded as authorization revocation.')
                self.assertNotIn(str(job.pk), {row.get('job_id') for row in pull_result[1].get('jobs', [])})

    def _client_post_package_action(self, name, package, body):
        client = Client()
        client.force_login(self.operator)
        url = reverse(name, kwargs={'pk': package.pk})
        return client.post(url, data=json.dumps(body), content_type='application/json')
