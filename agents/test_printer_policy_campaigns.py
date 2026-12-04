import hashlib
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from .execution_policies import run_execution_policy, save_execution_policy
from .models import (AgentJob, AgentMachine, AutomationDefinition, AutomationOccurrence,
    ADComputerEndpointBinding, ADComputerScopeSnapshot, ADComputerScopeState,
    IntelligentExecutionPolicy, IntelligentExecutionPolicyRevision, InventorySnapshot,
    PrinterOperationCampaign, PrinterOperationCampaignTarget)
from .printer_campaign_models import PrinterOperationCampaignAttempt
from .printer_campaigns import (PrinterCampaignError, process_printer_campaigns,
    sync_policy_printer_campaign, validate_printer_campaign_job_for_dispatch,
    _apply_policy_gate_to_target, _policy_campaign_gate, _reconcile_target)
from .printer_profiles import approve_printer_profile_revision, create_printer_profile_revision


PRINTER_SETTINGS = {
    'NIGHTOWL_JOB_AUTOMATIONS_ENABLED': True,
    'NIGHTOWL_PRINTER_POLICY_CAMPAIGNS_ENABLED': True,
    'NIGHTOWL_PRINTER_CAMPAIGNS_ENABLED': True,
    'NIGHTOWL_PRINTER_CAMPAIGNS_DISPATCH_ENABLED': True,
    'NIGHTOWL_PRINTER_CAMPAIGNS_DRY_RUN': False,
    'NIGHTOWL_PRINTER_CAMPAIGNS_GLOBAL_CONCURRENCY': 25,
    'NIGHTOWL_PRINTER_CAMPAIGNS_VERIFICATION_CONCURRENCY': 5,
    'NIGHTOWL_PRINTER_CAMPAIGNS_DEFAULT_CONCURRENCY': 5,
    'NIGHTOWL_PRINTER_CAMPAIGNS_ADMISSION_PER_ROUND': 25,
    'NIGHTOWL_PRINTER_CAMPAIGNS_OFFLINE_DAYS': 7,
    'NIGHTOWL_PRINTER_CAMPAIGNS_MAX_ADDITIONAL_RETRIES': 3,
    'NIGHTOWL_PRINTER_CAMPAIGNS_RETRY_DELAYS_SECONDS': ['900', '3600', '14400'],
    'NIGHTOWL_PRINTER_CAMPAIGNS_TIMEZONE': 'America/Sao_Paulo',
    'NIGHTOWL_PRINTER_OPERATIONS_ENABLED': True,
    'NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS': (),
    'NIGHTOWL_OPERATIONAL_ACTIONS_ENABLED': True,
    'NIGHTOWL_OPERATIONAL_ACTION_SCOPED_ONLY': False,
}


@override_settings(**PRINTER_SETTINGS)
class PrinterPolicyCampaignIntegrationTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.operator = get_user_model().objects.create_superuser('policy-printer-operator', password='synthetic-only')
        self.endpoint, _ = AgentMachine.create_with_token(hostname='POLICY-PRINTER-SYNTHETIC',
            domain='isolated.invalid', machine_id=str(uuid.uuid4()), agent_version='synthetic-v2',
            last_seen_at=self.now)
        self.endpoint.status = AgentMachine.STATUS_ONLINE
        self.endpoint.save(update_fields=['status', 'last_seen_at', 'updated_at'])
        InventorySnapshot.objects.create(machine=self.endpoint, hostname=self.endpoint.hostname,
            collected_at=self.now, received_at=self.now, raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2',
                    'operational_action:printer_profile_operation:2']}})
        self.profile, self.profile_revision = create_printer_profile_revision(self.operator,
            friendly_name='Policy synthetic printer', description='Test only', reason='Policy fixture',
            configuration={'schema_version': 2, 'connection': {'type': 'shared_unc', 'scope': 'machine',
                'path': r'\\print.example.test\Queue'},
                'driver': {'strategy': 'server_managed', 'name': '', 'architecture': ''}})
        approve_printer_profile_revision(self.operator, self.profile.pk, self.profile_revision.revision,
            'Synthetic approval')
        self.allowlist = (str(self.endpoint.pk),)

    def policy_data(self, **changes):
        data = {'name': 'Policy printer fixture', 'description': 'Synthetic only',
            'action_id': 'printer_operation_campaign', 'action_version': 1,
            'parameters': {'profile_id': str(self.profile.pk), 'profile_revision': self.profile_revision.revision,
                           'operation': 'install'},
            'endpoint_ids': [str(self.endpoint.pk)], 'trigger': 'manual',
            'timezone': 'America/Sao_Paulo', 'window_seconds': 900,
            'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 2,
            'offline_policy': 'wait', 'condition_handling': 'wait'}
        data.update(changes)
        return data

    def create_occurrence(self, *, request_id=None, now=None, **changes):
        policy, definition, revision = save_execution_policy(self.operator,
            self.policy_data(**changes), now=now or self.now)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            result = run_execution_policy(self.operator, policy.pk, definition.revision,
                str(request_id or uuid.uuid4()), now or self.now)[0]
        occurrence = AutomationOccurrence.objects.get(pk=result['id'])
        return policy, definition, revision, occurrence

    def test_policy_occurrence_flows_through_one_idempotent_08d_campaign_and_existing_executor(self):
        from .execution_policies import resolve_policy_target_scope
        request_id = str(uuid.uuid4())
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            policy, definition, revision, occurrence = self.create_occurrence(request_id=request_id)
        self.assertEqual(occurrence.status, 'campaign_enqueued')
        self.assertIsNone(occurrence.job_id)
        self.assertEqual(AgentJob.objects.count(), 0)
        campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision,
            source_window_start=occurrence.scheduled_for)
        from dashboard.printer_campaign_views import _campaign_summary
        self.assertEqual(_campaign_summary(campaign)['origin'], {
            'kind': 'execution_policy', 'policy_id': str(policy.pk),
            'policy_name': revision.name_snapshot, 'policy_revision': revision.revision,
            'window_start': occurrence.scheduled_for.isoformat()})
        target = campaign.targets.get(automation_occurrence=occurrence)
        self.assertEqual(campaign.source_policy_snapshot['scope_sha256'],
            resolve_policy_target_scope(revision, occurrences=[occurrence])['cohort_sha256'])
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_READY)
        self.assertEqual(campaign.operation, 'install')
        self.assertEqual(campaign.profile_snapshot['configuration_sha256'], self.profile_revision.configuration_sha256)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            process_printer_campaigns(now=self.now + timedelta(seconds=1), dry_run=False)
        target.refresh_from_db()
        job = target.current_job
        self.assertIsNotNone(job)
        self.assertEqual(job.payload['action_id'], 'printer_profile_operation')
        self.assertEqual(job.payload['action_version'], 2)
        self.assertEqual(job.payload['parameters']['operation'], 'install')
        self.assertEqual(PrinterOperationCampaignAttempt.objects.filter(target=target).count(), 1)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            self.assertTrue(validate_printer_campaign_job_for_dispatch(job, now=self.now + timedelta(seconds=2)))
        again = run_execution_policy(self.operator, policy.pk, definition.revision, request_id, self.now)[0]
        self.assertEqual(again['id'], str(occurrence.pk))
        self.assertEqual(PrinterOperationCampaign.objects.filter(source_policy_revision=revision).count(), 1)
        self.assertEqual(AgentJob.objects.count(), 1)

    def test_dynamic_ad_policy_freezes_printer_window_and_revalidates_binding_before_pull(self):
        from agents.ad_policy_scopes import _configuration_digest
        self.now = (timezone.now() + timedelta(seconds=10)).replace(microsecond=0)
        ad_config = {'ENABLED': True, 'SERVER_URI': 'ldaps://ad.isolated.invalid', 'DOMAIN': 'isolated.invalid',
            'REQUIRE_TLS': True, 'COMPUTER_DISCOVERY_ENABLED': True,
            'COMPUTER_SEARCH_BASE': 'DC=isolated,DC=invalid', 'COMPUTER_DISCOVERY_LIMIT': 5000,
            'COMPUTER_SCOPE_SYNC_INTERVAL_MINUTES': 15, 'COMPUTER_SCOPE_MAX_AGE_MINUTES': 30}
        with override_settings(AD_AUTH_CONFIG=ad_config,
                NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            record = {'object_guid': str(uuid.uuid4()), 'object_sid': 'S-1-5-21-501-502-503-1001',
                'domain_dns': 'isolated.invalid', 'distinguished_name':
                    f'CN={self.endpoint.hostname},DC=isolated,DC=invalid',
                'ou_dn': '', 'hostname': self.endpoint.hostname.casefold(),
                'fqdn': self.endpoint.hostname.casefold() + '.isolated.invalid',
                'enabled': True, 'operating_system': 'Windows 11',
                'group_identities': [], 'direct_group_identities': []}
            ad_snapshot = ADComputerScopeSnapshot.objects.create(status='complete', started_at=self.now,
                completed_at=self.now, expires_at=self.now + timedelta(minutes=30),
                configuration_sha256=_configuration_digest(), content_sha256='c' * 64,
                computers=[record], groups=[], active=True)
            ADComputerScopeState.objects.create(scope_key='computers', current_snapshot=ad_snapshot,
                last_attempt_at=self.now, last_status='complete')
            ADComputerEndpointBinding.objects.create(object_guid=record['object_guid'],
                object_sid=record['object_sid'], domain_dns='isolated.invalid', endpoint=self.endpoint,
                endpoint_uuid_snapshot=self.endpoint.pk, machine_id_snapshot=self.endpoint.machine_id,
                verified_at=self.now, verified_by=self.operator, verification_reason='Synthetic AD policy fixture')
            InventorySnapshot.objects.create(machine=self.endpoint, hostname=self.endpoint.hostname,
                collected_at=self.now, received_at=self.now, raw_payload={
                    'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                    'agent_version': self.endpoint.agent_version,
                    'agent': {'capabilities': ['jobs_protocol_v2',
                        'operational_action:printer_profile_operation:2']},
                    'collections': {'system': {'machine_type': 'workstation'}}})
            latest_heartbeat = InventorySnapshot.objects.filter(machine=self.endpoint,
                raw_payload__snapshot_source='heartbeat').order_by('-received_at', '-pk').first()
            from agents.ad_policy_scopes import _protected_scope_reason
            self.assertEqual(_protected_scope_reason(self.endpoint, record, {},
                {self.endpoint.pk: latest_heartbeat}, now=self.now), '', {
                    'received_at': latest_heartbeat.received_at.isoformat(),
                    'now': self.now.isoformat(), 'machine_id': latest_heartbeat.raw_payload.get('machine_id'),
                    'expected_machine_id': self.endpoint.machine_id,
                    'agent_version': latest_heartbeat.raw_payload.get('agent_version'),
                    'expected_agent_version': self.endpoint.agent_version,
                    'collections': latest_heartbeat.raw_payload.get('collections'),
                    'pilot': self.endpoint.is_pilot_endpoint, 'os_name': self.endpoint.os_name})
            empty = {'domains': [], 'ous': [], 'groups': [], 'endpoint_ids': [],
                     'include_sub_ous': False, 'include_nested_groups': False}
            scope_spec = {'include': {**empty, 'domains': ['isolated.invalid']}, 'exclude': empty}
            from agents.ad_policy_scopes import resolve_scope_spec
            scope_resolution = resolve_scope_spec(scope_spec, self.now)
            self.assertEqual(len(scope_resolution['targets']), 1, scope_resolution)
            policy, definition, revision = save_execution_policy(self.operator,
                self.policy_data(endpoint_ids=[], scope_spec=scope_spec), now=self.now)
            occurrence_id = str(uuid.uuid4())
            results = run_execution_policy(self.operator, policy.pk, definition.revision,
                occurrence_id, self.now)
            self.assertEqual(len(results), 1, results)
            result = results[0]
            occurrence = AutomationOccurrence.objects.get(pk=result['id'])
            campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision,
                source_window_start=occurrence.scheduled_for)
            target = campaign.targets.get(automation_occurrence=occurrence)
            self.assertEqual(occurrence.snapshot['ad_scope_identity']['object_guid'], record['object_guid'])
            self.assertEqual(target.identity_snapshot['ad_identity'], occurrence.snapshot['ad_scope_identity'])
            self.assertEqual(campaign.source_policy_snapshot['resolved_scope_snapshot_id'], str(ad_snapshot.pk))

            process_printer_campaigns(now=self.now + timedelta(seconds=1), dry_run=False)
            target.refresh_from_db()
            job = target.current_job
            self.assertIsNotNone(job, 'AD → policy → campaign → AgentJob should use the shared campaign executor')
            ADComputerEndpointBinding.objects.filter(endpoint=self.endpoint, active=True).update(active=False)
            with self.assertRaisesMessage(ValueError, 'printer_policy_dispatch_execution_policy_ad_identity_changed'):
                validate_printer_campaign_job_for_dispatch(job, now=self.now + timedelta(seconds=2))

    def test_policy_campaign_window_keeps_first_resolved_scope_without_later_expansion(self):
        from .execution_policies import resolve_policy_target_scope
        from .printer_campaigns import sync_policy_printer_campaign
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            _policy, _definition, revision, occurrence = self.create_occurrence()
            campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision,
                source_window_start=occurrence.scheduled_for)
            target_count = campaign.targets.count()
            later_endpoint, _token = AgentMachine.create_with_token(hostname='POLICY-PRINTER-LATER',
                domain='isolated.invalid', machine_id=str(uuid.uuid4()), agent_version='synthetic-v2',
                last_seen_at=self.now)
            later_snapshot = {'id': str(later_endpoint.pk), 'machine_id': later_endpoint.machine_id,
                'hostname': later_endpoint.hostname, 'domain': later_endpoint.domain}
            # Simulate a future dynamic resolver returning a wider set after the
            # original campaign window was frozen. Existing windows must not
            # call the resolver again or add this endpoint.
            with mock.patch('agents.execution_policies.resolve_policy_target_scope',
                    wraps=resolve_policy_target_scope) as resolver:
                second = AutomationOccurrence.objects.create(id=uuid.uuid4(), definition=revision.policy.automation_definition,
                    endpoint=later_endpoint, revision=revision.revision, scheduled_for=occurrence.scheduled_for,
                    expires_at=occurrence.expires_at, status='campaign_enqueued', snapshot={'target': later_snapshot})
                with self.assertRaisesMessage(PrinterCampaignError, 'printer_policy_target_outside_frozen_scope'):
                    sync_policy_printer_campaign(second, revision, self.operator, target_state='ready', now=self.now)
                resolver.assert_not_called()
            campaign.refresh_from_db()
            self.assertEqual(campaign.targets.count(), target_count)

    def test_read_only_verification_survives_policy_pause_and_expired_occurrence_without_mutation_grants(self):
        from django.contrib.auth.models import Permission
        from .printer_campaigns import queue_campaign_verification
        from .printer_operations import validate_printer_dispatch

        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            _policy, definition, _revision, occurrence = self.create_occurrence()
            campaign = PrinterOperationCampaign.objects.get(source_policy_revision=_revision,
                source_window_start=occurrence.scheduled_for)
            target = campaign.targets.get(automation_occurrence=occurrence)
            target.state = PrinterOperationCampaignTarget.STATE_EXPIRED
            target.reason_code = 'original_occurrence_window_expired'
            target.save(update_fields=['state', 'updated_at'])
            campaign.state = PrinterOperationCampaign.STATE_COMPLETED
            campaign.save(update_fields=['state'])
            definition.state = 'paused'
            definition.save(update_fields=['state', 'updated_at'])
            occurrence.expires_at = self.now - timedelta(seconds=1)
            occurrence.status = 'expired'
            occurrence.reason = 'original_occurrence_window_expired'
            occurrence.save(update_fields=['expires_at', 'status', 'reason'])

            reader = get_user_model().objects.create_user('printer-policy-readonly', is_staff=True)
            reader.user_permissions.add(*Permission.objects.filter(content_type__app_label='agents', codename__in=[
                'view_agentmachine', 'view_agentjob', 'view_printerprofile']))
            self.assertFalse(reader.has_perm('agents.add_agentjob'))
            denied = get_user_model().objects.create_user('printer-policy-without-read-scope', is_staff=True)
            with self.assertRaises(PermissionDenied):
                queue_campaign_verification(denied, campaign.pk, target.pk, str(uuid.uuid4()))
            with override_settings(NIGHTOWL_OPERATIONAL_ACTION_SCOPED_ONLY=True,
                    NIGHTOWL_OPERATIONAL_ACTION_SCOPES={str(self.endpoint.pk): {
                        'machine_id': self.endpoint.machine_id, 'operator_ids': [str(reader.pk)],
                        'actions': ['printer_profile_operation']}}):
                job = queue_campaign_verification(reader, campaign.pk, target.pk, str(uuid.uuid4()))
                target.refresh_from_db()
                self.assertEqual(target.current_job_id, job.pk)
                # The actual pull path keeps identity, allowlist, capability, profile,
                # scoped endpoint and read-RBAC checks while bypassing the expired
                # policy's mutation gate.
                validate_printer_dispatch(job)
            self.assertEqual(job.payload['parameters']['operation'], 'verify')

    def test_policy_pause_holds_campaign_and_revocation_blocks_queued_pull(self):
        from .execution_policies import control_execution_policy
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            policy, definition, revision, occurrence = self.create_occurrence()
        campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision)
        definition.state = 'paused'; definition.save(update_fields=['state', 'updated_at'])
        process_printer_campaigns(now=self.now + timedelta(seconds=1), dry_run=False)
        self.assertFalse(AgentJob.objects.exists())
        self.assertEqual(campaign.targets.get().state, PrinterOperationCampaignTarget.STATE_READY)
        definition.state = 'active'; definition.save(update_fields=['state', 'updated_at'])
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            process_printer_campaigns(now=self.now + timedelta(seconds=2), dry_run=False)
        target = campaign.targets.get(); job = target.current_job
        self.assertIsNotNone(job)
        definition.state = 'cancelled'; definition.save(update_fields=['state', 'updated_at'])
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            with self.assertRaisesMessage(ValueError, 'printer_policy_dispatch_execution_policy_cancelled'):
                validate_printer_campaign_job_for_dispatch(job, now=self.now + timedelta(seconds=3))
        job.refresh_from_db(); target.refresh_from_db(); occurrence.refresh_from_db()
        self.assertEqual(job.status, AgentJob.STATUS_CANCELLED)
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_BLOCKED)
        self.assertEqual(occurrence.status, 'blocked')

    def test_condition_change_before_materialization_waits_without_consuming_a_slot(self):
        conditions = {'operator': 'all', 'rules': [{'signal': 'endpoint.online', 'comparator': 'eq', 'value': True}]}
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            _, _, revision, occurrence = self.create_occurrence(conditions=conditions)
        campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision)
        with mock.patch('agents.execution_policies.evaluate_conditions', return_value={
                'state': 'indeterminate', 'operator': 'all', 'evaluated_at': self.now.isoformat(), 'rules': []}):
            with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
                result = process_printer_campaigns(now=self.now + timedelta(seconds=1), dry_run=False)
        occurrence.refresh_from_db()
        target = campaign.targets.get()
        self.assertEqual(result['admitted'], 0)
        self.assertEqual(occurrence.status, 'waiting_condition')
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_WAITING_CONDITION)
        self.assertFalse(AgentJob.objects.exists())

    def test_active_restart_intent_blocks_printer_mutation_without_consuming_a_job_slot(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            _, _, revision, occurrence = self.create_occurrence()
        campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision)
        with mock.patch('agents.restart_management.has_active_restart', return_value=True):
            with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
                process_printer_campaigns(now=self.now + timedelta(seconds=1), dry_run=False)
        occurrence.refresh_from_db()
        target = campaign.targets.get()
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_WAITING_CONFLICT)
        self.assertEqual(target.reason_code, 'restart_operation_conflict')
        self.assertEqual(occurrence.status, 'waiting_condition')
        self.assertFalse(AgentJob.objects.exists())

    def test_original_occurrence_expiry_blocks_late_campaign_dispatch(self):
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            _, _, revision, occurrence = self.create_occurrence()
        campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            process_printer_campaigns(now=occurrence.expires_at + timedelta(seconds=1), dry_run=False)
        target = campaign.targets.get(); occurrence.refresh_from_db()
        self.assertEqual(target.state, PrinterOperationCampaignTarget.STATE_EXPIRED)
        self.assertEqual(occurrence.status, 'expired')
        self.assertFalse(AgentJob.objects.exists())

    def test_recurring_policy_uses_existing_scheduler_and_creates_one_campaign_per_window(self):
        from .automation import scheduler_round
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            policy, definition, revision = save_execution_policy(self.operator, self.policy_data(
                trigger='recurring', schedule={'kind': 'interval', 'minutes': 15},
                starts_at=self.now.isoformat()), now=self.now)
            first = scheduler_round(now=self.now + timedelta(seconds=1), limit=10)
            first_occurrence = AutomationOccurrence.objects.get(definition=definition)
            first_campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision,
                source_window_start=first_occurrence.scheduled_for)
            definition.refresh_from_db()
            next_due = definition.next_due_at
            second = scheduler_round(now=next_due + timedelta(seconds=1), limit=10)
        self.assertEqual(first['processed'], 1)
        self.assertEqual(second['processed'], 1)
        self.assertEqual(AutomationOccurrence.objects.filter(definition=definition).count(), 2)
        self.assertEqual(PrinterOperationCampaign.objects.filter(source_policy_revision=revision).count(), 2)
        self.assertNotEqual(first_campaign.source_window_start,
            PrinterOperationCampaign.objects.filter(source_policy_revision=revision).order_by('-source_window_start').first().source_window_start)
        self.assertFalse(AgentJob.objects.exists())

    def test_recent_validated_tcp_state_is_reused_for_next_policy_occurrence(self):
        from .automation import materialize
        from .printer_campaign_models import PrinterOperationCampaignTarget
        tcp_profile, tcp_revision = create_printer_profile_revision(self.operator,
            friendly_name='Policy TCP synthetic', description='Test only', reason='TCP policy fixture',
            configuration={'schema_version': 2, 'connection': {'type': 'tcp_ip', 'scope': 'machine',
                'address': '192.0.2.55', 'queue_name': 'Synthetic Queue', 'protocol': 'raw',
                'protocol_parameters': {'port': 9100}},
                'driver': {'strategy': 'preinstalled', 'name': 'Synthetic Driver', 'architecture': 'x64'}})
        approve_printer_profile_revision(self.operator, tcp_profile.pk, tcp_revision.revision, 'Synthetic approval')
        self.profile, self.profile_revision = tcp_profile, tcp_revision
        policy_data = self.policy_data(trigger='recurring', schedule={'kind': 'interval', 'minutes': 15},
            starts_at=self.now.isoformat())
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            policy, definition, revision = save_execution_policy(self.operator, policy_data, now=self.now)
            materialize(definition, self.now, self.now, operator=self.operator)
            first_occurrence = AutomationOccurrence.objects.filter(definition=definition).get()
            first_campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision,
                source_window_start=first_occurrence.scheduled_for)
            first_target = first_campaign.targets.get(automation_occurrence=first_occurrence)
            process_printer_campaigns(now=self.now + timedelta(seconds=1), dry_run=False)
        first_target.refresh_from_db()
        job = first_target.current_job
        params = job.payload['parameters']
        profile_snapshot = json.loads(params['profile_snapshot_json'])
        queue_name = profile_snapshot['configuration']['connection']['queue_name']
        port_name = 'NW-' + hashlib.sha256(params['profile_snapshot_json'].encode()).hexdigest().upper()[:24]
        queue = {'name': queue_name, 'driver_name': 'Synthetic Driver',
            'driver_architecture': 'Windows x64', 'port_name': port_name,
            'computer_name': '', 'shared': False, 'share_name': ''}
        port = {'name': port_name, 'port_monitor': 'Standard TCP/IP Port', 'protocol': 'raw',
            'address': '192.0.2.55', 'port_number': 9100, 'lpr_queue_name': None,
            'lpr_byte_counting': None}
        result = {'machine_id': self.endpoint.machine_id, 'output': {
            'schema_version': 2, 'action_id': 'printer_profile_operation', 'action_version': 2,
            'success': True, 'machine_id': self.endpoint.machine_id,
            'profile_id': str(tcp_profile.pk), 'revision': tcp_revision.revision,
            'configuration_sha256': profile_snapshot['configuration_sha256'],
            'operation': 'install', 'state': 'verified', 'queue_name': queue_name,
            'changed': True, 'requires_logon': False, 'error_code': '',
            'evidence': {'before': {'observation': 'absent', 'context': 'service',
                'session_effectiveness': 'not_applicable', 'queue': None, 'port': None},
                'after': {'observation': 'present', 'context': 'service',
                    'session_effectiveness': 'not_applicable', 'queue': queue, 'port': port}}}}
        job.status = AgentJob.STATUS_COMPLETED
        job.result, job.started_at, job.dispatched_at, job.finished_at = result, self.now, self.now, self.now
        job.save(update_fields=['status', 'result', 'started_at', 'dispatched_at', 'finished_at', 'updated_at'])
        observed_at = self.now + timedelta(minutes=10)
        _reconcile_target(first_target, observed_at)
        first_target.refresh_from_db()
        self.assertEqual(first_target.state, PrinterOperationCampaignTarget.STATE_SUCCEEDED)

        second_due = self.now + timedelta(minutes=15)
        InventorySnapshot.objects.create(machine=self.endpoint, hostname=self.endpoint.hostname,
            collected_at=second_due, received_at=second_due, raw_payload={'snapshot_source': 'heartbeat',
                'machine_id': self.endpoint.machine_id, 'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2',
                    'operational_action:printer_profile_operation:2']}})
        self.endpoint.last_seen_at = second_due
        self.endpoint.save(update_fields=['last_seen_at', 'updated_at'])
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            materialize(definition, second_due, second_due, operator=self.operator)
            second_occurrence = AutomationOccurrence.objects.exclude(pk=first_occurrence.pk).get(definition=definition)
            second_campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision,
                source_window_start=second_occurrence.scheduled_for)
            second_target = second_campaign.targets.get(automation_occurrence=second_occurrence)
            gate, reason = _policy_campaign_gate(second_campaign, second_target, self.endpoint,
                second_due + timedelta(seconds=1))
            self.assertEqual((gate, reason), ('satisfied', 'recent_verified_printer_state'))
            _apply_policy_gate_to_target(second_target, gate, reason, second_due + timedelta(seconds=1))
        second_target.refresh_from_db(); second_occurrence.refresh_from_db()
        self.assertEqual(second_target.state, PrinterOperationCampaignTarget.STATE_SUCCEEDED)
        self.assertEqual(second_occurrence.status, 'campaign_satisfied')
        self.assertEqual(AgentJob.objects.count(), 1)


@override_settings(**PRINTER_SETTINGS)
class PrinterPolicyCampaignScaleTests(TestCase):
    def test_policy_scope_resolver_uses_frozen_uuid_identity_and_rejects_duplicate_ids(self):
        from .execution_policies import resolve_policy_target_scope
        revision = mock.Mock(action_id='printer_operation_campaign', scope_spec={}, scope_snapshot=[{
            'id': str(uuid.uuid4()), 'machine_id': 'synthetic-machine-id',
            'hostname': 'SYNTHETIC-NAME', 'domain': 'isolated.invalid'}])
        result = resolve_policy_target_scope(revision)
        self.assertEqual(result['source'], 'frozen_endpoint_identity')
        self.assertEqual(result['targets'][0]['machine_id'], 'synthetic-machine-id')
        self.assertEqual(len(result['cohort_sha256']), 64)
        revision.scope_snapshot.append(dict(revision.scope_snapshot[0]))
        with self.assertRaisesMessage(ValueError, 'execution_policy_scope_invalid'):
            resolve_policy_target_scope(revision)

    def test_policy_scope_resolver_preserves_frozen_ad_identity_and_cohort_digest(self):
        from .execution_policies import resolve_policy_target_scope
        endpoint_id = str(uuid.uuid4())
        snapshot_id = str(uuid.uuid4())
        ad_identity = {'object_guid': str(uuid.uuid4()).upper(), 'object_sid': 'S-1-5-21-10-20-30-1001',
            'domain_dns': 'isolated.invalid', 'snapshot_id': snapshot_id}
        revision = mock.Mock(action_id='printer_operation_campaign', scope_spec={}, scope_snapshot=[{
            'target': {'id': endpoint_id, 'machine_id': 'synthetic-machine-id',
                'hostname': 'SYNTHETIC-NAME', 'domain': 'isolated.invalid'},
            'ad_identity': ad_identity}])
        first = resolve_policy_target_scope(revision)
        self.assertEqual(first['targets'][0]['ad_identity']['object_guid'], ad_identity['object_guid'].lower())
        self.assertEqual(first['targets'][0]['ad_identity']['snapshot_id'], snapshot_id)
        second = resolve_policy_target_scope(revision)
        self.assertEqual(first['cohort_sha256'], second['cohort_sha256'])
        revision.scope_snapshot[0]['ad_identity']['object_sid'] = 'S-1-5-21-10-20-30-1002'
        changed = resolve_policy_target_scope(revision)
        self.assertNotEqual(first['cohort_sha256'], changed['cohort_sha256'])

    def test_resolver_merges_occurrence_ad_identity_into_one_frozen_cohort(self):
        from types import SimpleNamespace
        from .execution_policies import resolve_policy_target_scope
        endpoint_id = str(uuid.uuid4())
        snapshot_id = str(uuid.uuid4())
        ad_identity = {'object_guid': str(uuid.uuid4()), 'object_sid': 'S-1-5-21-1-2-3-100',
            'domain_dns': 'isolated.invalid', 'snapshot_id': snapshot_id}
        revision = mock.Mock(action_id='printer_operation_campaign', scope_spec={}, scope_snapshot=[{
            'id': endpoint_id, 'machine_id': 'machine-100', 'hostname': 'HOST-100',
            'domain': 'isolated.invalid'}])
        occurrence = SimpleNamespace(endpoint_id=endpoint_id, snapshot={
            'ad_scope_identity': ad_identity, 'ad_scope_snapshot_id': snapshot_id})
        resolved = resolve_policy_target_scope(revision, occurrences=[occurrence])
        self.assertEqual(resolved['snapshot_id'], snapshot_id)
        self.assertEqual(resolved['targets'][0]['ad_identity'], ad_identity)
        self.assertEqual(len(resolved['cohort_sha256']), 64)

    def test_dynamic_ad_scope_uses_resolved_window_occurrences_not_stale_preview_targets(self):
        from types import SimpleNamespace
        from .execution_policies import resolve_policy_target_scope
        endpoint_id = str(uuid.uuid4())
        snapshot_id = str(uuid.uuid4())
        ad_identity = {'object_guid': str(uuid.uuid4()), 'object_sid': 'S-1-5-21-1-2-3-101',
            'domain_dns': 'isolated.invalid', 'snapshot_id': snapshot_id}
        occurrence = SimpleNamespace(endpoint_id=endpoint_id, snapshot={
            'target': {'id': endpoint_id, 'machine_id': 'machine-from-window',
                'hostname': 'HOST-FROM-WINDOW', 'domain': 'isolated.invalid'},
            'ad_scope_identity': ad_identity, 'ad_scope_snapshot_id': snapshot_id})
        revision = mock.Mock(action_id='printer_operation_campaign', scope_snapshot=[],
            scope_spec={'include': {'groups': [{'object_guid': str(uuid.uuid4())}]}})
        resolved = resolve_policy_target_scope(revision, occurrences=[occurrence])
        self.assertEqual(resolved['source'], 'resolved_policy_window')
        self.assertEqual(resolved['targets'][0]['machine_id'], 'machine-from-window')
        self.assertEqual(resolved['targets'][0]['ad_identity'], ad_identity)
        self.assertEqual(resolved['snapshot_id'], snapshot_id)

    def test_policy_scope_accepts_up_to_one_thousand_synthetic_printer_targets(self):
        from .execution_policies import _normalize_policy_data
        now = timezone.now().replace(microsecond=0)
        actor = get_user_model().objects.create_superuser('policy-printer-scale-operator')
        # No endpoint records are synthesized or operated on by this parser
        # test; it validates the immutable UUID-cohort boundary at policy save.
        profile, revision = create_printer_profile_revision(actor, friendly_name='Scale fixture',
            description='Synthetic only', reason='Scale test', configuration={
                'schema_version': 2, 'connection': {'type': 'shared_unc', 'scope': 'machine',
                    'path': r'\\print.example.test\Scale'},
                'driver': {'strategy': 'server_managed', 'name': '', 'architecture': ''}})
        approve_printer_profile_revision(actor, profile.pk, revision.revision, 'Synthetic approval')
        data = {'name': '1,000 endpoint printer policy', 'description': '',
            'action_id': 'printer_operation_campaign', 'action_version': 1,
            'parameters': {'profile_id': str(profile.pk), 'profile_revision': revision.revision, 'operation': 'install'},
            'endpoint_ids': [str(uuid.uuid4()) for _ in range(1000)], 'trigger': 'manual',
            'timezone': 'America/Sao_Paulo', 'window_seconds': 900,
            'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 5,
            'offline_policy': 'wait', 'condition_handling': 'wait'}
        normalized = _normalize_policy_data(actor, data, now)
        self.assertEqual(len(normalized['endpoint_ids']), 1000)
        data['endpoint_ids'].append(str(uuid.uuid4()))
        with self.assertRaisesMessage(ValueError, 'invalid_targets'):
            _normalize_policy_data(actor, data, now)

    def test_campaign_target_bulk_materialization_handles_one_thousand_synthetic_endpoints(self):
        from .execution_policies import resolve_policy_target_scope
        from .printer_campaigns import _profile_snapshot
        from .models import PrinterOperationCampaignTarget
        now = timezone.now().replace(microsecond=0)
        actor = get_user_model().objects.create_superuser('policy-printer-bulk-operator')
        endpoint, _ = AgentMachine.create_with_token(hostname='POLICY-PRINTER-BULK', domain='isolated.invalid',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=now)
        snapshot = {'id': str(endpoint.pk), 'machine_id': endpoint.machine_id,
            'hostname': endpoint.hostname, 'domain': endpoint.domain}
        profile, profile_revision = create_printer_profile_revision(actor, friendly_name='Bulk fixture',
            description='Synthetic only', reason='Bulk test', configuration={
                'schema_version': 2, 'connection': {'type': 'shared_unc', 'scope': 'machine',
                    'path': r'\\print.example.test\Bulk'},
                'driver': {'strategy': 'server_managed', 'name': '', 'architecture': ''}})
        approve_printer_profile_revision(actor, profile.pk, profile_revision.revision, 'Synthetic approval')
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=(str(endpoint.pk),)):
            policy_data = {'name': 'Bulk policy fixture', 'description': 'Synthetic only',
                'action_id': 'printer_operation_campaign', 'action_version': 1,
                'parameters': {'profile_id': str(profile.pk), 'profile_revision': profile_revision.revision,
                               'operation': 'install'}, 'endpoint_ids': [str(endpoint.pk)],
                'trigger': 'manual', 'timezone': 'America/Sao_Paulo', 'window_seconds': 900,
                'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 5,
                'offline_policy': 'wait', 'condition_handling': 'wait'}
            policy, definition, revision = save_execution_policy(actor, policy_data, now=now)
            occurrence_id = uuid.uuid5(definition.pk, str(uuid.uuid4()) + str(endpoint.pk))
            occurrence = AutomationOccurrence.objects.create(id=occurrence_id, definition=definition,
                endpoint=endpoint, revision=revision.revision, scheduled_for=now,
                expires_at=now + timedelta(minutes=15), status='campaign_enqueued',
                snapshot={'target': snapshot})
            synthetic_scope = [snapshot] + [{'id': str(uuid.uuid4()), 'machine_id': str(uuid.uuid4()),
                'hostname': f'SYNTHETIC-{index:04d}', 'domain': 'isolated.invalid'}
                for index in range(999)]
            IntelligentExecutionPolicyRevision.objects.filter(pk=revision.pk).update(scope_snapshot=synthetic_scope)
            revision.refresh_from_db()
            scope = resolve_policy_target_scope(revision)
            self.assertEqual(len(scope['targets']), 1000)
            fake_targets = [{'endpoint_uuid': row['id'], 'machine_id': row['machine_id'],
                'hostname': row['hostname'], 'agent_version': 'synthetic-v2', 'state': 'ready',
                'reason_code': ''} for row in scope['targets']]
            with mock.patch('agents.printer_campaigns.preview_printer_campaign', return_value={
                    'profile': _profile_snapshot(str(profile.pk), profile_revision.revision),
                    'targets': fake_targets, 'summary': {'eligible': 1000}}):
                campaign, target = sync_policy_printer_campaign(occurrence, revision, actor,
                    target_state='ready', now=now)
        self.assertEqual(campaign.targets.count(), 1000)
        self.assertEqual(PrinterOperationCampaignTarget.objects.filter(campaign=campaign,
            state=PrinterOperationCampaignTarget.STATE_WAITING_CONDITION).count(), 999)
        self.assertEqual(str(target.endpoint_uuid_snapshot), str(endpoint.pk))


@override_settings(**PRINTER_SETTINGS)
class PrinterPolicyCampaignPostgreSQLTests(TransactionTestCase):
    reset_sequences = True
    # Reuse the isolated fixture builder without invoking the SQLite TestCase setup.
    policy_data = PrinterPolicyCampaignIntegrationTests.policy_data

    @skipUnlessDBFeature('has_select_for_update')
    def test_concurrent_workers_bind_one_campaign_to_the_policy_window(self):
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL integration gate runs this case on PostgreSQL.')
        self.assertTrue(any(item.name == 'printer_policy_campaign_window_unique'
            for item in PrinterOperationCampaign._meta.constraints))
        self.assertEqual(PrinterOperationCampaign._meta.get_field('source_policy_revision').remote_field.on_delete.__name__, 'PROTECT')
        PrinterPolicyCampaignIntegrationTests.setUp(self)
        with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
            _, _, revision, occurrence = PrinterPolicyCampaignIntegrationTests.create_occurrence(self)
        campaign = PrinterOperationCampaign.objects.get(source_policy_revision=revision)
        campaign.targets.update(automation_occurrence=None)
        campaign.targets.all().delete()
        campaign.delete()
        barrier = __import__('threading').Barrier(2)
        occurrence_id, revision_id, actor_id = occurrence.pk, revision.pk, self.operator.pk

        def bind_campaign():
            close_old_connections()
            try:
                from .models import IntelligentExecutionPolicyRevision
                actor = get_user_model().objects.get(pk=actor_id)
                current_occurrence = AutomationOccurrence.objects.get(pk=occurrence_id)
                current_revision = IntelligentExecutionPolicyRevision.objects.get(pk=revision_id)
                barrier.wait(timeout=10)
                with override_settings(NIGHTOWL_PRINTER_OPERATIONS_ALLOWED_ENDPOINT_IDS=self.allowlist):
                    result, target = sync_policy_printer_campaign(current_occurrence, current_revision, actor,
                        target_state='ready', now=self.now)
                return str(result.pk), str(target.pk)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: bind_campaign(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(PrinterOperationCampaign.objects.filter(source_policy_revision=revision,
            source_window_start=occurrence.scheduled_for).count(), 1)
        self.assertEqual(PrinterOperationCampaignTarget.objects.filter(
            automation_occurrence=occurrence).count(), 1)
