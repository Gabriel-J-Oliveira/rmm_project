import os
import shutil
import subprocess
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from agents.models import (AgentMachine, InventorySnapshot, SoftwareOperationReconciliation,
                           SoftwarePackageOperation, SoftwarePackageRecord, AgentJob)
from agents.printer_profiles import approve_printer_profile_revision, create_printer_profile_revision


class SoftwareCenterDataTests(TestCase):
    def setUp(self):
        self.operator = get_user_model().objects.create_superuser('software-center-operator')
        self.client.force_login(self.operator)

    def endpoint(self, hostname, token_digit):
        return AgentMachine.objects.create(
            hostname=hostname, machine_id=str(uuid.uuid4()), agent_token_hash=token_digit * 64,
            status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(),
        )

    def test_manual_operation_ui_uses_permanent_homologated_authorization(self):
        user_model = get_user_model()
        legacy_operator = user_model.objects.create_user('software-legacy-permission', is_staff=True)
        legacy_operator.user_permissions.add(Permission.objects.get(
            content_type__app_label='agents', codename='execute_softwarepackageoperation'))
        self.client.force_login(legacy_operator)
        response = self.client.get(reverse('software-inventory'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-can-execute-operations="false"')

        permanent_operator = user_model.objects.create_user('software-permanent-permission', is_staff=True)
        permanent_operator.user_permissions.add(Permission.objects.get(
            content_type__app_label='agents', codename='use_homologated_operations'))
        self.client.force_login(permanent_operator)
        response = self.client.get(reverse('software-inventory'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-can-execute-operations="true"')

    def snapshot(self, endpoint, *, name='Acme Client', version='2.1', age=timedelta(minutes=5)):
        collected = timezone.now() - age
        return InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=collected,
            received_at=timezone.now(), installed_software=[{
                'name': name, 'display_name': name, 'publisher': 'Acme Ltd', 'version': version,
            }],
        )

    def test_inventory_api_aggregates_real_latest_snapshots_and_freshness(self):
        current_endpoint = self.endpoint('LAB-SOFT-01', '1')
        stale_endpoint = self.endpoint('LAB-SOFT-02', '2')
        missing_endpoint = self.endpoint('LAB-SOFT-03', '3')
        self.snapshot(current_endpoint, version='2.1')
        self.snapshot(stale_endpoint, version='2.0', age=timedelta(hours=30))

        response = self.client.get(reverse('software-inventory-data'))

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload['items']), 1)
        item = payload['items'][0]
        self.assertEqual(item['name'], 'Acme Client')
        self.assertEqual(item['publisher'], 'Acme Ltd')
        self.assertEqual(item['versions'], ['2.0', '2.1'])
        self.assertEqual(item['endpoint_count'], 2)
        self.assertEqual((item['current_count'], item['stale_count']), (1, 1))
        self.assertEqual(item['unknown_count'], 0)
        self.assertEqual({entry['id'] for entry in item['endpoints']}, {str(current_endpoint.id), str(stale_endpoint.id)})
        self.assertEqual(payload['summary']['without_inventory_count'], 1)
        self.assertNotIn(str(missing_endpoint.id), {entry['id'] for entry in item['endpoints']})

    def test_empty_inventory_does_not_fall_back_to_demo_data(self):
        self.endpoint('LAB-EMPTY-01', '4')
        response = self.client.get(reverse('software-inventory-data'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'], [])
        self.assertEqual(response.json()['summary']['without_inventory_count'], 1)

    def test_future_collection_timestamp_is_reported_as_unknown(self):
        endpoint = self.endpoint('LAB-FUTURE-01', 'b')
        collected = timezone.now() + timedelta(hours=1)
        InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=collected,
            received_at=timezone.now(), installed_software=[{'name': 'Clock App', 'version': '1.0'}],
        )

        payload = self.client.get(reverse('software-inventory-data')).json()

        self.assertEqual(payload['items'][0]['unknown_count'], 1)
        self.assertEqual(payload['summary']['unknown_endpoint_count'], 1)

    def test_inactive_endpoint_inventory_is_not_presented_as_current_inventory(self):
        endpoint = self.endpoint('LAB-REMOVED-01', 'a')
        endpoint.is_active = False
        endpoint.save(update_fields=['is_active'])
        self.snapshot(endpoint)

        payload = self.client.get(reverse('software-inventory-data')).json()

        self.assertEqual(payload['items'], [])
        self.assertEqual(payload['summary']['endpoint_count'], 0)
        self.assertEqual(payload['summary']['endpoints_with_inventory'], 0)

    def test_empty_upload_catalog_is_returned_as_empty_not_sample_data(self):
        response = self.client.get(reverse('software-packages-data'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['items'], [])
        self.assertContains(self.client.get(reverse('software-inventory')), 'data-software-packages-state')

    def test_inventory_search_uses_real_software_publisher_version_and_endpoint(self):
        endpoint = self.endpoint('LAB-SEARCH-01', '5')
        self.snapshot(endpoint, name='Night Owl Support', version='8.0')
        self.assertEqual(self.client.get(reverse('software-inventory-data'), {'q': 'LAB-SEARCH'}).json()['items'][0]['name'], 'Night Owl Support')
        self.assertEqual(self.client.get(reverse('software-inventory-data'), {'publisher': 'Acme Ltd'}).json()['items'][0]['name'], 'Night Owl Support')
        self.assertEqual(self.client.get(reverse('software-inventory-data'), {'q': 'no-such-software'}).json()['items'], [])

    def test_central_page_exposes_campaign_tab_without_enabling_dispatch(self):
        response = self.client.get(reverse('software-inventory'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Softwares coletados')
        self.assertContains(response, 'Uploads')
        self.assertContains(response, 'Distribuição')
        self.assertContains(response, 'data-software-campaigns-enabled="false"')
        self.assertContains(response, 'data-software-campaign-dispatch-enabled="false"')
        self.assertContains(response, 'data-software-campaign-dry-run="true"')
        self.assertContains(response, 'Adicionar arquivo de instalação')
        self.assertContains(response, 'data-can-upload="true"')
        self.assertNotContains(response, 'data-software-add-upload disabled')
        self.assertNotContains(response, 'MockNightowlApi')
        self.assertNotContains(response, 'Nova implantação')
        self.assertNotContains(response, 'Criar pacote mockado')

    def test_campaign_api_remains_fail_closed_by_default(self):
        response = self.client.post(reverse('software-campaign-preview'), data='{}', content_type='application/json')
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()['error'], 'software_campaigns_disabled')
        self.assertEqual(self.client.get(reverse('software-campaign-endpoints')).status_code, 200)
        self.assertEqual(self.client.get(reverse('software-campaign-list') + '?page=invalid').status_code, 400)
        self.assertEqual(self.client.get(reverse('software-campaign-list')).json()['page'], 1)

    def test_package_metadata_api_is_read_only_and_preserves_approval_audit_fields(self):
        record = SoftwarePackageRecord.objects.create(
            friendly_name='Cliente corporativo', original_filename='client_setup.msi',
            package_type=SoftwarePackageRecord.TYPE_MSI, version='4.2.0', size_bytes=4096,
            sha256='a' * 64, signature_status=SoftwarePackageRecord.SIGNATURE_VALID,
            signer='Acme Ltd', approval_status=SoftwarePackageRecord.STATUS_APPROVED,
            approved_at=timezone.now(), approved_by=self.operator, created_by=self.operator,
        )
        before = SoftwarePackageRecord.objects.count()
        response = self.client.get(reverse('software-packages-data'))
        item = response.json()['items'][0]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(item['id'], str(record.id))
        self.assertEqual(item['friendly_name'], 'Cliente corporativo')
        self.assertEqual(item['original_filename'], 'client_setup.msi')
        self.assertEqual(item['package_type'], 'msi')
        self.assertEqual(item['sha256'], 'a' * 64)
        self.assertEqual(item['approved_by'], self.operator.get_username())
        self.assertEqual(item['operation_readiness'], {'install': False, 'update': False, 'uninstall': False})
        self.assertGreaterEqual(SoftwarePackageRecord.objects.count(), before)
        self.assertFalse(hasattr(record, 'binary_file'))
        self.assertEqual(self.client.post(reverse('software-packages-data')).status_code, 405)
        self.assertEqual(self.client.post(reverse('software-inventory-data')).status_code, 405)

    def test_package_catalog_rejects_invalid_type_at_model_validation(self):
        record = SoftwarePackageRecord(
            friendly_name='Invalid type', package_type='ps1',
        )
        with self.assertRaises(ValidationError):
            record.full_clean()

    def test_non_technical_operator_cannot_view_software_center_or_apis(self):
        user = get_user_model().objects.create_user('software-viewer')
        client = Client()
        client.force_login(user)
        self.assertIn(client.get(reverse('software-inventory')).status_code, {302, 403})
        self.assertIn(client.get(reverse('software-inventory-data')).status_code, {302, 403})
        self.assertIn(client.get(reverse('software-packages-data')).status_code, {302, 403})


@skipUnless(os.environ.get('NIGHTOWL_TEST_BROWSER_E2E') == '1', 'Explicit isolated browser gate required')
@override_settings(
    NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT=Path(tempfile.gettempdir()) / ('nightowl-software-center-' + uuid.uuid4().hex),
    NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_CONFIGURED=True,
    NIGHTOWL_SOFTWARE_PACKAGE_MAX_UPLOAD_BYTES=1024 * 1024,
)
class SoftwareCenterVisualTests(StaticLiveServerTestCase):
    @classmethod
    def tearDownClass(cls):
        root = Path(settings.NIGHTOWL_SOFTWARE_PACKAGE_STORAGE_ROOT)
        super().tearDownClass()
        shutil.rmtree(root, ignore_errors=True)

    def test_software_center_real_data_drawer_responsive_layout_and_screenshots(self):
        operator = get_user_model().objects.create_superuser('software-center-browser')
        self.client.force_login(operator)
        endpoint = AgentMachine.objects.create(
            hostname='LAB-SOFTWARE-BROWSER', machine_id=str(uuid.uuid4()), agent_token_hash='9' * 64,
            status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(),
        )
        InventorySnapshot.objects.create(
            machine=endpoint, hostname=endpoint.hostname, collected_at=timezone.now(), received_at=timezone.now(),
            installed_software=[{'name': 'Visual App', 'publisher': 'Visual Vendor', 'version': '1.5'}],
        )
        old_endpoint = AgentMachine.objects.create(
            hostname='LAB-SOFTWARE-STALE', machine_id=str(uuid.uuid4()), agent_token_hash='8' * 64,
            status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(),
        )
        InventorySnapshot.objects.create(
            machine=old_endpoint, hostname=old_endpoint.hostname,
            collected_at=timezone.now() - timedelta(hours=30), received_at=timezone.now(),
            installed_software=[
                {'name': 'Visual App', 'publisher': 'Visual Vendor', 'version': '1.4'},
                {'name': 'Old Only App', 'publisher': 'Old Vendor', 'version': '0.8'},
            ],
        )
        campaign_endpoint = AgentMachine.objects.create(
            hostname='LAB-PRINTER-CAMPAIGN', machine_id=str(uuid.uuid4()), agent_token_hash='6' * 64,
            status=AgentMachine.STATUS_ONLINE, last_seen_at=timezone.now(),
        )
        InventorySnapshot.objects.create(machine=campaign_endpoint, hostname=campaign_endpoint.hostname,
            collected_at=timezone.now(), received_at=timezone.now(), raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': campaign_endpoint.machine_id,
                'agent_version': campaign_endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2', 'operational_action:printer_profile_operation:2']},
            })
        SoftwarePackageRecord.objects.create(
            friendly_name='Visual Installer', original_filename='visual-installer.exe',
            package_type=SoftwarePackageRecord.TYPE_EXE, version='1.5', size_bytes=2048,
            sha256='b' * 64, signature_status=SoftwarePackageRecord.SIGNATURE_VALID,
            signer='Visual Vendor', approval_status=SoftwarePackageRecord.STATUS_DRAFT,
            created_by=operator,
        )
        visual_package = SoftwarePackageRecord.objects.get(friendly_name='Visual Installer')
        inconclusive_job = AgentJob.objects.create(endpoint=campaign_endpoint,
            job_type=AgentJob.TYPE_INSTALL_SOFTWARE, status=AgentJob.STATUS_FAILED,
            error_code='SOFTWARE_INSTALLED_STATE_UNCONFIRMED', exit_code=0, finished_at=timezone.now())
        historical_operation = SoftwarePackageOperation.objects.create(
            request_id=uuid.uuid4(), job=inconclusive_job, endpoint=campaign_endpoint,
            endpoint_uuid_snapshot=campaign_endpoint.pk, machine_id_snapshot=campaign_endpoint.machine_id,
            package=visual_package, operation='install', artifact_sha256='c' * 64,
            artifact_revision=1, profile_revision=1, profile_sha256='d' * 64,
            operator=operator, authorization='synthetic browser history', snapshot={'package': {'friendly_name': 'Visual Installer'}},
        )
        SoftwareOperationReconciliation.objects.create(
            operation=historical_operation, job=inconclusive_job, package=visual_package,
            endpoint_uuid_snapshot=campaign_endpoint.pk, machine_id_snapshot=campaign_endpoint.machine_id,
            outcome=SoftwareOperationReconciliation.OUTCOME_TARGET_STATE_REACHED,
            evidence={'source': 'authenticated_software_collection', 'inventory_snapshot_id': 'visual-snapshot',
                      'identity_method': 'package_name_and_publisher',
                      'observed': {'identity': 'Visual Installer', 'present': True, 'version': '', 'publisher': ''}},
            evidence_sha256='e' * 64, actor=operator, actor_snapshot=operator.get_username(),
        )
        unc_profile, _ = create_printer_profile_revision(operator, friendly_name='Finance Queue',
            description='Fila compartilhada para o fixture visual', reason='Fixture local visual', configuration={
                'schema_version': 1,
                'connection': {'type':'shared_unc', 'scope':'machine', 'path':r'\\print01.example.test\Finance'},
                'driver': {'strategy':'server_managed', 'name':'', 'architecture':''},
            })
        approve_printer_profile_revision(operator, unc_profile.pk, 1, 'Fixture visual sintético')
        create_printer_profile_revision(operator, friendly_name='Reception Printer',
            description='Destino TCP/IP de fixture', reason='Fixture local visual', configuration={
                'schema_version': 2,
                'connection': {'type':'tcp_ip', 'scope':'user', 'address':'192.0.2.80',
                               'queue_name':'Reception Queue', 'protocol':'raw',
                               'protocol_parameters':{'port':9100}},
                'driver': {'strategy':'preinstalled', 'name':'Contoso Universal', 'architecture':'x64'},
            })
        jobs_before_browser = AgentJob.objects.count()
        analysis_fixture = {
            'schema_version': 1, 'status': 'complete', 'analyzed_at': timezone.now().isoformat(),
            'artifact_size_bytes': 512,
            'fields': {
                'product_name': {'value': 'Visual MSI Product', 'state': 'detected',
                                 'source': 'MSI Property table.ProductName', 'interpretation': ''},
                'manufacturer': {'value': 'Visual Vendor', 'state': 'detected',
                                 'source': 'MSI Property table.Manufacturer', 'interpretation': ''},
                'product_version': {'value': '2.4.1', 'state': 'detected',
                                    'source': 'MSI Property table.ProductVersion',
                                    'interpretation': 'Não confirma a versão instalada.'},
                'product_code': {'value': '11111111-1111-4111-8111-111111111111', 'state': 'detected',
                                 'source': 'MSI Property table.ProductCode', 'interpretation': ''},
                'upgrade_code': {'value': None, 'state': 'unknown', 'source': None, 'interpretation': ''},
                'architecture': {'value': 'x64', 'state': 'detected', 'source': 'MSI summary', 'interpretation': ''},
                'technology': {'value': 'Windows Installer (MSI)', 'state': 'detected',
                               'source': 'validated MSI structure', 'interpretation': ''},
                'file_version': {'value': None, 'state': 'unknown', 'source': None, 'interpretation': ''},
                'original_filename': {'value': None, 'state': 'unknown', 'source': None, 'interpretation': ''},
                'file_description': {'value': None, 'state': 'unknown', 'source': None, 'interpretation': ''},
                'internal_name': {'value': None, 'state': 'unknown', 'source': None, 'interpretation': ''},
            },
            'signature': {'metadata_present': False, 'validation_status': 'not_performed', 'candidates': [],
                          'note': 'Metadados não validam Authenticode.'},
            'profile_suggestions': {
                'operations': {
                    'install': {'status': 'suggested', 'method': 'msi', 'arguments': [],
                                'product_code': '11111111-1111-4111-8111-111111111111',
                                'source': 'MSI Property table.ProductCode', 'review_required': True},
                    'update': {'status': 'suggested', 'method': 'msi_upgrade', 'arguments': [],
                               'product_code': '11111111-1111-4111-8111-111111111111',
                               'source': 'MSI Property table.ProductCode', 'review_required': True},
                    'uninstall': {'status': 'suggested', 'method': 'msi_product_code',
                                  'product_code': '11111111-1111-4111-8111-111111111111',
                                  'source': 'MSI Property table.ProductCode', 'review_required': True},
                },
                'detection': {'status': 'suggested', 'mode': 'all',
                              'checks': [{'method': 'msi_product_code',
                                          'product_code': '11111111-1111-4111-8111-111111111111'}],
                              'source': 'MSI Property table.ProductCode', 'review_required': True},
                'expected_installed_version': {'value': '2.4.1', 'source': 'MSI Property table.ProductVersion',
                                               'status': 'candidate', 'note': 'Confirme após instalação.'},
            },
            'warnings': [],
        }
        with override_settings(
            NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED=True,
            NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED=False,
            NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN=True,
            NIGHTOWL_PRINTER_OPERATIONS_ENABLED=True,
            NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(campaign_endpoint.pk),),
            NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED=True,
        ):
            with patch('dashboard.software_package_views.analyze_installer_file', return_value=analysis_fixture):
                result = subprocess.run(
                    ['node', str(Path(settings.BASE_DIR) / 'tests/frontend/test_software_center_visual.cjs')],
                    env={**os.environ, 'NIGHTOWL_E2E_SERVER': self.live_server_url,
                         'NIGHTOWL_E2E_SESSION': self.client.cookies['sessionid'].value,
                         'NIGHTOWL_E2E_PRINTER_ENDPOINT': str(campaign_endpoint.pk)},
                    capture_output=True, encoding='utf-8', timeout=120,
                )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(AgentJob.objects.count(), jobs_before_browser,
                         'Printer profile management must never create remote jobs.')
