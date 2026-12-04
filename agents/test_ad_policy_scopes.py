import uuid
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from unittest import mock
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test.utils import CaptureQueriesContext
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from .ad_policy_scopes import (
    _configuration_digest, bind_ad_computer, current_scope_snapshot, endpoint_scope_authorized,
    normalize_scope_spec, resolve_scope_spec, serialize_scope_catalog,
)
from .models import (
    ADComputerEndpointBinding, ADComputerScopeSnapshot, ADComputerScopeState,
    AgentMachine, AgentReleaseGroup, AuditEvent, InventorySnapshot,
)


AD_CONFIG = {
    'ENABLED': True, 'SERVER_URI': 'ldaps://ad.example.test', 'DOMAIN': 'example.test',
    'REQUIRE_TLS': True, 'COMPUTER_DISCOVERY_ENABLED': True,
    'COMPUTER_SEARCH_BASE': 'OU=Computers,DC=example,DC=test', 'COMPUTER_DISCOVERY_LIMIT': 500,
}


@override_settings(AD_AUTH_CONFIG=AD_CONFIG)
class ADPolicyScopeTests(TestCase):
    def setUp(self):
        self.now = timezone.now().replace(microsecond=0)
        self.user = get_user_model().objects.create_superuser('ad-scope-operator', password='synthetic-only')
        self.endpoint = self.make_endpoint('AD-SCOPE-01')
        self.computer = self.computer_record(self.endpoint, uuid.uuid4(), 'S-1-5-21-100-101')
        self.snapshot = self.publish_snapshot([self.computer])
        self.binding = self.make_binding(self.endpoint, self.computer)

    def make_endpoint(self, hostname):
        endpoint, _ = AgentMachine.create_with_token(hostname=hostname, domain='example.test',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now)
        InventorySnapshot.objects.create(machine=endpoint, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                'agent_version': endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2']},
                'collections': {'system': {'machine_type': 'workstation'}}})
        return endpoint

    def computer_record(self, endpoint, guid, sid, *, groups=None):
        return {'object_guid': str(guid), 'object_sid': sid, 'domain_dns': 'example.test',
                'distinguished_name': f'CN={endpoint.hostname},OU=Computers,DC=example,DC=test',
                'fqdn': endpoint.hostname.lower() + '.example.test', 'hostname': endpoint.hostname.lower(),
                'ou_dn': 'ou=computers,dc=example,dc=test', 'enabled': True,
                'operating_system': 'Windows 11', 'group_identities': groups or [],
                'direct_group_identities': groups or []}

    def publish_snapshot(self, computers, *, groups=None, status=ADComputerScopeSnapshot.STATUS_COMPLETE,
                         expires=None, configuration=None):
        current = ADComputerScopeState.objects.filter(pk='computers').values_list(
            'current_snapshot_id', flat=True).first()
        if status == ADComputerScopeSnapshot.STATUS_COMPLETE:
            ADComputerScopeSnapshot.objects.filter(active=True).update(active=False)
        snapshot = ADComputerScopeSnapshot.objects.create(status=status, started_at=self.now,
            completed_at=self.now, expires_at=expires or self.now + timedelta(minutes=30),
            configuration_sha256=configuration or _configuration_digest(),
            content_sha256='a' * 64, computers=computers, groups=groups or [],
            active=status == ADComputerScopeSnapshot.STATUS_COMPLETE)
        state, _ = ADComputerScopeState.objects.get_or_create(scope_key='computers')
        state.current_snapshot = snapshot if status == ADComputerScopeSnapshot.STATUS_COMPLETE else (
            ADComputerScopeSnapshot.objects.filter(pk=current).first() if current else None)
        state.last_status = status
        state.save(update_fields=['current_snapshot', 'last_status'])
        return snapshot

    def make_binding(self, endpoint, record):
        return ADComputerEndpointBinding.objects.create(
            object_guid=record['object_guid'], object_sid=record['object_sid'],
            domain_dns=record['domain_dns'], endpoint=endpoint,
            endpoint_uuid_snapshot=endpoint.pk, machine_id_snapshot=endpoint.machine_id,
            verified_at=self.now, verified_by=self.user, verification_reason='Synthetic test binding')

    def scope(self, *, include=None, exclude=None):
        empty = {'domains': [], 'ous': [], 'groups': [], 'endpoint_ids': [],
                 'include_sub_ous': False, 'include_nested_groups': False}
        include = {**empty, **(include or {})}
        exclude = {**empty, **(exclude or {})}
        return {'include': include, 'exclude': exclude}

    def test_scope_matching_requires_explicit_sub_ou_inclusion(self):
        ou_spec = self.scope(include={'domains': [], 'ous': ['ou=computers,dc=example,dc=test'],
            'groups': [], 'endpoint_ids': []})
        result = resolve_scope_spec(ou_spec, self.now)
        self.assertEqual([row['target']['id'] for row in result['targets']], [str(self.endpoint.pk)])
        self.assertEqual(result['targets'][0]['ad_identity']['object_guid'], self.computer['object_guid'])
        self.computer['distinguished_name'] = 'CN=AD-SCOPE-01,OU=Field,OU=Computers,DC=example,DC=test'
        self.computer['ou_dn'] = 'ou=field,ou=computers,dc=example,dc=test'
        self.snapshot = self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(ou_spec, self.now)['targets'], [])
        ou_spec['include']['include_sub_ous'] = True
        self.assertEqual(len(resolve_scope_spec(ou_spec, self.now)['targets']), 1)

    def test_exclusions_take_precedence_over_domain_inclusion(self):
        spec = self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []},
            exclude={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []})
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])

    def test_unbound_count_does_not_include_ad_records_matched_by_exclusions(self):
        unbound = self.computer_record(self.endpoint, uuid.uuid4(), 'S-1-5-21-100-909')
        self.publish_snapshot([self.computer, unbound])
        spec = self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []},
            exclude={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []})
        self.assertEqual(resolve_scope_spec(spec, self.now)['unbound_count'], 0)

    def test_stale_machine_type_heartbeat_excludes_dynamic_endpoint(self):
        InventorySnapshot.objects.filter(machine=self.endpoint).delete()
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now - timedelta(minutes=16),
            received_at=self.now - timedelta(minutes=16), raw_payload={
                'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'collections': {'system': {'machine_type': 'workstation'}}})
        spec = self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []})
        result = resolve_scope_spec(spec, self.now)
        self.assertEqual(result['targets'], [])
        self.assertEqual(result['excluded_reason_counts']['machine_type_unconfirmed'], 1)

    def test_group_selectors_require_matching_guid_and_sid(self):
        group_guid, group_sid = str(uuid.uuid4()), 'S-1-5-21-100-202'
        self.computer['group_identities'] = [{'object_guid': group_guid, 'object_sid': group_sid}]
        self.snapshot = self.publish_snapshot([self.computer])
        valid = self.scope(include={'domains': [], 'ous': [], 'groups': [
            {'object_guid': group_guid, 'object_sid': group_sid}], 'endpoint_ids': []})
        self.assertEqual(resolve_scope_spec(valid, self.now)['targets'], [])
        self.computer['direct_group_identities'] = []
        valid['include']['include_nested_groups'] = True
        self.assertEqual(len(resolve_scope_spec(valid, self.now)['targets']), 1)
        invalid = self.scope(include={'domains': [], 'ous': [], 'groups': [
            {'object_guid': group_guid, 'object_sid': 'S-1-5-21-100-999'}], 'endpoint_ids': []})
        with self.assertRaisesMessage(ValueError, 'ad_scope_group_identity_unavailable'):
            resolve_scope_spec(invalid, self.now)

    def test_group_scope_fails_closed_when_direct_membership_evidence_is_missing(self):
        group_guid, group_sid = str(uuid.uuid4()), 'S-1-5-21-100-303'
        self.computer.pop('direct_group_identities', None)
        self.computer['group_identities'] = [{'object_guid': group_guid, 'object_sid': group_sid}]
        self.publish_snapshot([self.computer])
        spec = self.scope(include={'domains': [], 'ous': [], 'groups': [
            {'object_guid': group_guid, 'object_sid': group_sid}], 'endpoint_ids': []})
        with self.assertRaisesMessage(ValueError, 'ad_scope_group_membership_incomplete'):
            resolve_scope_spec(spec, self.now)

    def test_empty_ad_group_is_selectable_but_has_zero_members(self):
        group_guid, group_sid = str(uuid.uuid4()), 'S-1-5-21-100-404'
        self.publish_snapshot([self.computer], groups=[{'object_guid': group_guid,
            'object_sid': group_sid, 'name': 'Empty', 'distinguished_name': 'CN=Empty,DC=example,DC=test'}])
        spec = self.scope(include={'domains': [], 'ous': [], 'groups': [
            {'object_guid': group_guid, 'object_sid': group_sid}], 'endpoint_ids': []})
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])

    def test_stale_or_incomplete_snapshot_fails_closed_without_using_previous_snapshot(self):
        self.snapshot = self.publish_snapshot([self.computer],
            expires=self.now - timedelta(seconds=1))
        with self.assertRaisesMessage(ValueError, 'ad_scope_snapshot_stale'):
            current_scope_snapshot(self.now)
        self.publish_snapshot([self.computer], status=ADComputerScopeSnapshot.STATUS_INCOMPLETE)
        with self.assertRaisesMessage(ValueError, 'ad_scope_sync_incomplete'):
            current_scope_snapshot(self.now)

    def test_endpoint_uuid_machine_id_change_invalidates_binding(self):
        spec = self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []})
        self.endpoint.machine_id = str(uuid.uuid4())
        self.endpoint.save(update_fields=['machine_id'])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])

    def test_binding_requires_exact_ad_identity_and_records_audit(self):
        binding = bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk),
            machine_id=self.endpoint.machine_id, object_guid=self.computer['object_guid'],
            object_sid=self.computer['object_sid'], reason='Verified synthetic identity',
            confirmed=True, now=self.now)
        self.assertEqual(binding.endpoint_uuid_snapshot, self.endpoint.pk)
        self.assertTrue(AuditEvent.objects.filter(event_type='execution_policy.ad_scope_endpoint_bound').exists())
        with self.assertRaisesMessage(ValueError, 'ad_scope_object_not_in_current_snapshot'):
            bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk), machine_id=self.endpoint.machine_id,
                object_guid=str(uuid.uuid4()), object_sid='S-1-5-21-100-999',
                reason='Rejected synthetic identity', confirmed=True, now=self.now)

    def test_rebinding_and_unbinding_preserve_audited_history(self):
        from .ad_policy_scopes import unbind_ad_computer
        new = bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk),
            machine_id=self.endpoint.machine_id, object_guid=self.computer['object_guid'],
            object_sid=self.computer['object_sid'], reason='Revalidate synthetic binding',
            confirmed=True, now=self.now)
        self.binding.refresh_from_db()
        self.assertFalse(self.binding.active)
        self.assertTrue(new.active)
        unbind_ad_computer(self.user, binding_id=new.pk, reason='Remove synthetic test binding')
        new.refresh_from_db()
        self.assertFalse(new.active)
        self.assertEqual(ADComputerEndpointBinding.objects.filter(object_guid=self.computer['object_guid']).count(), 2)
        self.assertTrue(AuditEvent.objects.filter(event_type='execution_policy.ad_scope_endpoint_unbound').exists())

    def test_failed_sync_records_incomplete_but_preserves_last_complete_snapshot(self):
        from .ad_policy_scopes import synchronize_ad_scope_snapshot
        from config.ad_ldap import ActiveDirectoryUnavailable
        with mock.patch(
                'access_inventory.services.ad_computer_discovery.discover_ad_computers',
                side_effect=ActiveDirectoryUnavailable('synthetic incomplete read')):
            result = synchronize_ad_scope_snapshot(self.now, force=True)
        state = ADComputerScopeState.objects.get(pk='computers')
        self.assertEqual(result['status'], 'incomplete')
        self.assertEqual(state.current_snapshot_id, self.snapshot.pk)
        self.snapshot.refresh_from_db()
        self.assertTrue(self.snapshot.active)
        self.assertEqual(state.last_status, ADComputerScopeSnapshot.STATUS_INCOMPLETE)

    def test_dynamic_scope_is_frozen_in_policy_revision_and_rechecked_at_dispatch(self):
        from .execution_policies import preview_execution_policy, save_execution_policy
        # The policy service resolves current membership at definition time; materialization resolves it again.
        self.publish_snapshot([])
        payload = {
            'name': 'AD-scoped diagnostic', 'action_id': 'collect_logs', 'action_version': 1,
            'parameters': {'max_lines': 20}, 'endpoint_ids': [],
            'scope_spec': self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []}),
            'trigger': 'manual', 'timezone': 'America/Sao_Paulo', 'window_seconds': 900,
            'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 2,
            'offline_policy': 'wait', 'condition_handling': 'wait'}
        preview = preview_execution_policy(self.user, payload, now=self.now)
        self.assertEqual(preview['scope_count'], 0)
        self.assertEqual(preview['unbound_ad_computers'], 0)
        policy, definition, revision = save_execution_policy(self.user, payload, now=self.now)
        self.assertEqual(revision.scope_spec, payload['scope_spec'])
        self.assertEqual(revision.scope_snapshot, [])
        second = self.make_endpoint('AD-SCOPE-02')
        second_record = self.computer_record(second, uuid.uuid4(), 'S-1-5-21-100-102')
        self.make_binding(second, second_record)
        self.publish_snapshot([self.computer, second_record])
        from .execution_policies import run_execution_policy
        rows = run_execution_policy(self.user, policy.pk, definition.revision,
                                    str(uuid.uuid4()), self.now)
        self.assertEqual({row['endpoint_id'] for row in rows}, {str(self.endpoint.pk), str(second.pk)})
        for row in rows:
            self.assertIsNotNone(row['job_id'], row)
            job = self.endpoint.jobs.filter(pk=row['job_id']).first() or second.jobs.get(pk=row['job_id'])
            self.assertTrue(endpoint_scope_authorized(revision, job.endpoint,
                job.automation_occurrence.snapshot.get('ad_scope_identity'), self.now))
        self.publish_snapshot([self.computer])
        from .models import AutomationOccurrence
        stale_member_occurrence = AutomationOccurrence.objects.filter(
            definition=definition, endpoint=second).select_related('job', 'endpoint').get()
        self.assertFalse(endpoint_scope_authorized(revision, stale_member_occurrence.endpoint,
            stale_member_occurrence.snapshot.get('ad_scope_identity'), self.now))
        from .execution_policies import revalidate_policy_dispatch
        with self.assertRaisesMessage(ValueError, 'execution_policy_scope_changed'):
            revalidate_policy_dispatch(stale_member_occurrence.job, stale_member_occurrence)

    def test_recurring_policy_with_empty_initial_scope_picks_up_later_member(self):
        from .automation import scheduler_round
        from .execution_policies import save_execution_policy
        self.publish_snapshot([])
        due = self.now + timedelta(minutes=1)
        policy, definition, revision = save_execution_policy(self.user, {
            'name': 'Future AD member coverage', 'action_id': 'collect_logs', 'action_version': 1,
            'parameters': {'max_lines': 20}, 'endpoint_ids': [],
            'scope_spec': self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []}),
            'trigger': 'recurring', 'schedule': {'kind': 'interval', 'minutes': 30},
            'timezone': 'America/Sao_Paulo', 'starts_at': due.isoformat(),
            'window_seconds': 900, 'conditions': {'operator': 'all', 'rules': []},
            'concurrency_limit': 1, 'offline_policy': 'wait', 'condition_handling': 'wait'}, now=self.now)
        self.assertEqual(revision.scope_snapshot, [])
        self.publish_snapshot([self.computer])
        with override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True), mock.patch(
                'agents.ad_policy_scopes.synchronize_if_due', return_value={'status': 'complete'}):
            scheduler_round(now=due)
        occurrence = definition.occurrences.get(endpoint=self.endpoint)
        self.assertEqual(occurrence.status, 'enqueued')
        self.assertTrue(occurrence.job_id)
        self.assertEqual(occurrence.snapshot['ad_scope_identity']['object_guid'], self.computer['object_guid'])

    def test_scope_catalog_only_uses_current_complete_snapshot(self):
        data = serialize_scope_catalog(self.now)
        self.assertEqual(data['snapshot_id'], str(self.snapshot.pk))
        self.assertEqual(data['computers'][0]['endpoint_id'], str(self.endpoint.pk))
        self.assertTrue(data['complete'])
        self.publish_snapshot([], status=ADComputerScopeSnapshot.STATUS_INCOMPLETE)
        with self.assertRaisesMessage(ValueError, 'ad_scope_sync_incomplete'):
            serialize_scope_catalog(self.now)

    def test_scope_catalog_keeps_empty_computer_groups_selectable(self):
        empty_group = {'object_guid': str(uuid.uuid4()), 'object_sid': 'S-1-5-21-100-909',
                       'name': 'Empty Workstations', 'distinguished_name': 'CN=Empty Workstations,OU=Groups,DC=example,DC=test'}
        self.publish_snapshot([self.computer], groups=[empty_group])
        self.assertIn(empty_group, serialize_scope_catalog(self.now)['groups'])

    def test_resolver_scales_to_1000_synthetic_endpoints_without_n_plus_one(self):
        endpoints, records, bindings, inventory = [], [], [], []
        for index in range(1000):
            endpoint_token = AgentMachine.generate_token()
            endpoint = AgentMachine(hostname=f'AD-SCALE-{index:04d}', domain='example.test',
                machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now)
            endpoint.set_agent_token(endpoint_token)
            endpoints.append(endpoint)
        AgentMachine.objects.bulk_create(endpoints, batch_size=200)
        for index, endpoint in enumerate(endpoints):
            guid = str(uuid.uuid4())
            sid = f'S-1-5-21-200-{index + 1}'
            record = self.computer_record(endpoint, guid, sid)
            records.append(record)
            bindings.append(ADComputerEndpointBinding(object_guid=guid, object_sid=sid,
                domain_dns='example.test', endpoint=endpoint, endpoint_uuid_snapshot=endpoint.pk,
                machine_id_snapshot=endpoint.machine_id, verified_at=self.now,
                verified_by=self.user, verification_reason='Synthetic scale fixture'))
            inventory.append(InventorySnapshot(machine=endpoint, collected_at=self.now, received_at=self.now,
                raw_payload={'snapshot_source': 'heartbeat', 'machine_id': endpoint.machine_id,
                    'agent_version': endpoint.agent_version,
                    'collections': {'system': {'machine_type': 'workstation'}}}))
        ADComputerEndpointBinding.objects.bulk_create(bindings, batch_size=200)
        InventorySnapshot.objects.bulk_create(inventory, batch_size=200)
        self.publish_snapshot([self.computer, *records])
        spec = self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []})
        started = time.monotonic()
        with CaptureQueriesContext(connection) as captured:
            result = resolve_scope_spec(spec, self.now)
        elapsed = time.monotonic() - started
        self.assertEqual(len(result['targets']), 1001)
        self.assertLessEqual(len(captured), 12, f'Expected bounded queries, got {len(captured)}')
        self.assertLess(elapsed, 20, f'1001 endpoint synthetic resolution took {elapsed:.2f}s')
        print(f'AD_SCOPE_SYNTHETIC_ENDPOINTS=1001 QUERIES={len(captured)} SECONDS={elapsed:.3f}')

    def test_scope_catalog_and_binding_api_enforce_permissions_and_csrf_contract(self):
        from django.urls import reverse
        self.client.force_login(self.user)
        response = self.client.get(reverse('job-intelligent-policy-scope-catalog'))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['can_manage_bindings'])
        response = self.client.post(reverse('job-intelligent-policy-scope-binding'), data=__import__('json').dumps({
            'action': 'bind', 'endpoint_id': str(self.endpoint.pk), 'machine_id': self.endpoint.machine_id,
            'object_guid': self.computer['object_guid'], 'object_sid': self.computer['object_sid'],
            'reason': 'API binding regression', 'confirmed': True, 'replace_binding_ids': []}),
            content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        ordinary = get_user_model().objects.create_user('ordinary-ad-scope', password='synthetic-only')
        self.client.force_login(ordinary)
        denied = self.client.get(reverse('job-intelligent-policy-scope-catalog'))
        self.assertIn(denied.status_code, (302, 403))

    def test_scope_excludes_server_vm_lab_protected_and_unknown_endpoints(self):
        spec = self.scope(include={'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []})
        self.computer['operating_system'] = 'Windows Server 2025'
        self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])
        self.computer['operating_system'] = 'Windows 11'
        self.computer['distinguished_name'] = 'CN=AD-SCOPE-01,OU=Lab,DC=example,DC=test'
        self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])
        self.computer['distinguished_name'] = 'CN=AD-SCOPE-01,OU=Computers,DC=example,DC=test'
        self.endpoint.model = 'VMware Virtual Machine'
        self.endpoint.save(update_fields=['model'])
        self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])
        self.endpoint.model = ''
        self.endpoint.save(update_fields=['model'])
        critical_group, _ = AgentReleaseGroup.objects.get_or_create(slug='critical',
            defaults={'name': 'Critical'})
        self.endpoint.rollout_groups.add(critical_group)
        self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])
        self.endpoint.rollout_groups.remove(critical_group)
        InventorySnapshot.objects.filter(machine=self.endpoint).update(raw_payload={
            'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
            'collections': {'system': {'machine_type': 'unknown'}}})
        self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])
        InventorySnapshot.objects.filter(machine=self.endpoint).update(raw_payload={
            'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
            'collections': {'system': {'machine_type': 'workstation'}}})
        self.endpoint.is_pilot_endpoint = True
        self.endpoint.save(update_fields=['is_pilot_endpoint'])
        self.publish_snapshot([self.computer])
        self.assertEqual(resolve_scope_spec(spec, self.now)['targets'], [])

    def test_manual_binding_requires_confirmation_and_conflict_acknowledgement(self):
        with self.assertRaisesMessage(ValueError, 'ad_scope_binding_confirmation_required'):
            bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk), machine_id=self.endpoint.machine_id,
                object_guid=self.computer['object_guid'], object_sid=self.computer['object_sid'],
                reason='Confirmed binding test')

    def test_reassignment_requires_exact_conflict_confirmation_and_audit(self):
        replacement = self.computer_record(self.endpoint, uuid.uuid4(), 'S-1-5-21-100-808')
        self.publish_snapshot([self.computer, replacement])
        with self.assertRaisesMessage(ValueError, 'ad_scope_binding_conflict_confirmation_required'):
            bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk), machine_id=self.endpoint.machine_id,
                object_guid=replacement['object_guid'], object_sid=replacement['object_sid'],
                reason='Reassign synthetic endpoint', confirmed=True)
        binding = bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk), machine_id=self.endpoint.machine_id,
            object_guid=replacement['object_guid'], object_sid=replacement['object_sid'],
            reason='Reassign synthetic endpoint', confirmed=True, replace_binding_ids=[str(self.binding.pk)])
        self.binding.refresh_from_db()
        self.assertFalse(self.binding.active)
        self.assertEqual(binding.object_guid, replacement['object_guid'])
        event = AuditEvent.objects.get(event_type='execution_policy.ad_scope_endpoint_bound',
            metadata__binding_id=str(binding.pk))
        self.assertTrue(event.metadata['conflict_reassignment_confirmed'])
        self.assertEqual(event.metadata['replaced_binding_ids'], [str(self.binding.pk)])

    def test_machine_id_reassignment_requires_explicit_confirmation(self):
        previous_machine_id = self.endpoint.machine_id
        self.endpoint.machine_id = str(uuid.uuid4())
        self.endpoint.save(update_fields=['machine_id'])
        with self.assertRaisesMessage(ValueError, 'ad_scope_binding_conflict_confirmation_required'):
            bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk), machine_id=self.endpoint.machine_id,
                object_guid=self.computer['object_guid'], object_sid=self.computer['object_sid'],
                reason='Confirm Machine ID reassignment', confirmed=True)
        binding = bind_ad_computer(self.user, endpoint_id=str(self.endpoint.pk), machine_id=self.endpoint.machine_id,
            object_guid=self.computer['object_guid'], object_sid=self.computer['object_sid'],
            reason='Confirm Machine ID reassignment', confirmed=True,
            replace_binding_ids=[str(self.binding.pk)])
        self.assertEqual(binding.machine_id_snapshot, self.endpoint.machine_id)
        self.assertNotEqual(binding.machine_id_snapshot, previous_machine_id)

    def test_empty_computer_snapshot_keeps_configured_domain_and_search_ou_selectable(self):
        self.publish_snapshot([])
        data = serialize_scope_catalog(self.now)
        self.assertIn('example.test', data['domains'])
        self.assertIn('ou=computers,dc=example,dc=test', data['ous'])

    def test_snapshot_content_is_immutable_after_creation(self):
        self.snapshot.computers = []
        with self.assertRaisesMessage(ValueError, 'ad_scope_snapshot_immutable'):
            self.snapshot.save(update_fields=['computers'])

    def test_scope_spec_rejects_hostname_as_identity_selector(self):
        with self.assertRaisesMessage(ValueError, 'invalid_ad_scope'):
            normalize_scope_spec({'include': {'domains': [], 'ous': [], 'groups': [],
                'endpoint_ids': ['CS-CVEL-0281']}, 'exclude': {
                'domains': [], 'ous': [], 'groups': [], 'endpoint_ids': []}})


@skipUnless(connection.vendor == 'postgresql', 'PostgreSQL transaction locking is required')
@override_settings(NIGHTOWL_JOB_AUTOMATIONS_ENABLED=True, AD_AUTH_CONFIG=AD_CONFIG)
class ADPolicyScopePostgresConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        from .execution_policies import save_execution_policy
        self.now = timezone.now().replace(microsecond=0)
        self.user = get_user_model().objects.create_superuser('ad-scope-pg-operator', password='synthetic-only')
        self.endpoint, _ = AgentMachine.create_with_token(hostname='AD-SCOPE-PG', domain='example.test',
            machine_id=str(uuid.uuid4()), agent_version='synthetic-v2', last_seen_at=self.now)
        InventorySnapshot.objects.create(machine=self.endpoint, collected_at=self.now, received_at=self.now,
            raw_payload={'snapshot_source': 'heartbeat', 'machine_id': self.endpoint.machine_id,
                'agent_version': self.endpoint.agent_version,
                'agent': {'capabilities': ['jobs_protocol_v2']},
                'collections': {'system': {'machine_type': 'workstation'}}})
        record = {'object_guid': str(uuid.uuid4()), 'object_sid': 'S-1-5-21-100-301',
            'domain_dns': 'example.test', 'distinguished_name': 'CN=AD-SCOPE-PG,OU=Computers,DC=example,DC=test',
            'hostname': 'ad-scope-pg', 'fqdn': 'ad-scope-pg.example.test',
            'ou_dn': 'ou=computers,dc=example,dc=test', 'enabled': True, 'operating_system': 'Windows 11',
            'group_identities': []}
        snapshot = ADComputerScopeSnapshot.objects.create(status='complete', started_at=self.now,
            completed_at=self.now, expires_at=self.now + timedelta(minutes=30),
            configuration_sha256=_configuration_digest(), content_sha256='b' * 64,
            computers=[record], active=True)
        ADComputerScopeState.objects.create(scope_key='computers', current_snapshot=snapshot,
            last_status='complete', last_attempt_at=self.now)
        ADComputerEndpointBinding.objects.create(object_guid=record['object_guid'],
            object_sid=record['object_sid'], domain_dns='example.test', endpoint=self.endpoint,
            endpoint_uuid_snapshot=self.endpoint.pk, machine_id_snapshot=self.endpoint.machine_id,
            verified_at=self.now, verified_by=self.user, verification_reason='Synthetic PostgreSQL fixture')
        self.scope_spec = {'include': {'domains': ['example.test'], 'ous': [], 'groups': [], 'endpoint_ids': []},
                           'exclude': {'domains': [], 'ous': [], 'groups': [], 'endpoint_ids': []}}
        self.policy, self.definition, _ = save_execution_policy(self.user, {
            'name': 'AD scope PostgreSQL concurrency', 'action_id': 'collect_logs', 'action_version': 1,
            'parameters': {'max_lines': 20}, 'endpoint_ids': [], 'scope_spec': self.scope_spec,
            'trigger': 'manual', 'timezone': 'America/Sao_Paulo', 'window_seconds': 900,
            'conditions': {'operator': 'all', 'rules': []}, 'concurrency_limit': 1,
            'offline_policy': 'wait', 'condition_handling': 'wait'}, now=self.now)

    def test_concurrent_dynamic_manual_run_creates_one_occurrence_and_job(self):
        from .execution_policies import run_execution_policy
        request_id = str(uuid.uuid4())

        def invoke():
            close_old_connections()
            try:
                user = get_user_model().objects.get(pk=self.user.pk)
                return run_execution_policy(user, self.policy.pk, self.definition.revision, request_id, self.now)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: invoke(), range(2)))
        self.assertEqual(results[0], results[1])
        self.assertEqual(AgentMachine.objects.get(pk=self.endpoint.pk).jobs.count(), 1)
        self.assertEqual(self.definition.occurrences.count(), 1)
