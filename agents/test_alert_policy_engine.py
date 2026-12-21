import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from agents.alert_policy_engine import (
    _decisions,
    _breach,
    _evidence,
    _inventory,
    _inventory_timestamp,
    _projected_inventory_rows,
    TYPES,
    evaluate_policies,
)
from agents.alerting import evaluate_all_alerts
from agents.models import AgentMachine, AlertPolicy, EndpointAlert, EndpointPerformanceSample, InventorySnapshot


class AlertPolicyEngineTests(TestCase):
    def setUp(self):
        self.endpoint = AgentMachine.objects.create(
            hostname='desktop', agent_token_hash='a' * 64, status=AgentMachine.STATUS_ONLINE,
        )
        self.now = timezone.now().replace(microsecond=0)
        self.rules = list(AlertPolicy.objects.filter(enabled=True).prefetch_related('endpoints'))

    def snapshot(self, *, age=0, free=0):
        return InventorySnapshot.objects.create(
            machine=self.endpoint, hostname=self.endpoint.hostname,
            collected_at=self.now - timedelta(minutes=age),
            disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': free}],
        )

    def evaluate(self, **kwargs):
        with patch('agents.alert_policy_engine.timezone.now', return_value=self.now):
            return evaluate_policies(self.endpoint, self.rules, **kwargs)

    def test_preserves_legacy_ack_and_requires_fresh_recovery(self):
        old = self.endpoint.alerts.create(
            alert_type='disk_low', severity='warning', title='Disco', description='Alerta legado',
            status=EndpointAlert.STATUS_ACKNOWLEDGED, acknowledged_at=self.now,
            metadata={'dedupe_key': 'disk_low:C:'}, muted_until=self.now + timedelta(hours=1),
        )
        self.snapshot(free=None)
        self.evaluate()
        old.refresh_from_db()
        self.assertEqual(old.source, '')
        self.now += timedelta(minutes=1)
        self.snapshot()
        self.assertEqual(self.evaluate(dry_run=True)[1]['updated'], 1)
        old.refresh_from_db()
        self.assertEqual(old.source, '')
        self.evaluate()
        old.refresh_from_db()
        self.assertEqual(old.source, 'alert_policy')
        self.assertEqual(old.severity, 'critical')
        self.assertEqual(old.status, EndpointAlert.STATUS_ACKNOWLEDGED)
        self.assertIsNotNone(old.muted_until)
        self.assertEqual(self.endpoint.alerts.count(), 1)
        self.now += timedelta(days=2)
        self.snapshot(age=1441, free=30)
        self.evaluate()
        old.refresh_from_db()
        self.assertEqual(old.status, EndpointAlert.STATUS_ACKNOWLEDGED)
        self.snapshot(free=30)
        self.evaluate()
        old.refresh_from_db()
        self.assertEqual(old.status, EndpointAlert.STATUS_RESOLVED)

    def test_hysteresis_preserves_critical_until_lower_threshold(self):
        self.snapshot(free=2)
        self.evaluate()
        for free, severity in [(8, 'critical'), (10, 'warning'), (20, 'warning')]:
            self.now += timedelta(minutes=1)
            self.snapshot(free=free)
            self.evaluate()
            alert = self.endpoint.alerts.get()
            self.assertEqual(alert.severity, severity)
        self.assertEqual(alert.status, EndpointAlert.STATUS_RESOLVED)

    def test_sustained_signal_needs_consecutive_qualified_windows(self):
        for offset in range(16):
            end = self.now - timedelta(minutes=offset)
            EndpointPerformanceSample.objects.create(
                endpoint=self.endpoint, sample_id=uuid.uuid4(), schema_version=2, resolution_seconds=60,
                collected_at=end - timedelta(minutes=1), window_end_at=end, collection_duration_ms=60000,
                metric_summaries={'metrics': {'cpu.usage_percent': {'min': 96, 'max': 99, 'count': 4 if offset == 5 else 6}}},
            )
        self.evaluate()
        self.assertFalse(self.endpoint.alerts.exists())
        row = self.endpoint.performance_samples.get(window_end_at=self.now - timedelta(minutes=5))
        row.metric_summaries['metrics']['cpu.usage_percent']['count'] = 5
        row.save(update_fields=['metric_summaries'])
        self.evaluate()
        self.evaluate()
        self.assertEqual(self.endpoint.alerts.get().severity, 'warning')
        self.endpoint.performance_samples.filter(window_end_at=self.now).delete()
        self.now += timedelta(minutes=10)
        self.evaluate()
        self.assertEqual(self.endpoint.alerts.get().status, EndpointAlert.STATUS_OPEN)

    def test_heartbeat_with_inherited_disk_does_not_refresh_evidence(self):
        row = self.snapshot()
        row.raw_payload = {
            'snapshot_source': 'heartbeat',
            'heartbeat_inventory': {'inherited': {
                'disks': {'collected_at': (self.now - timedelta(days=2)).isoformat()},
            }},
        }
        row.save(update_fields=['raw_payload'])
        self.evaluate()
        self.assertFalse(self.endpoint.alerts.exists())

    def test_offline_recovery_requires_known_online_state(self):
        self.endpoint.last_seen_at = self.now - timedelta(hours=80)
        self.endpoint.status = AgentMachine.STATUS_OFFLINE
        self.endpoint.save(update_fields=['status', 'last_seen_at'])
        self.evaluate()
        alert = self.endpoint.alerts.get()
        self.assertEqual(alert.severity, 'critical')
        self.endpoint.status = AgentMachine.STATUS_UNKNOWN
        self.endpoint.save(update_fields=['status'])
        self.evaluate()
        alert.refresh_from_db()
        self.assertEqual(alert.status, EndpointAlert.STATUS_OPEN)
        self.endpoint.status = AgentMachine.STATUS_ONLINE
        self.endpoint.last_seen_at = self.now
        self.endpoint.save(update_fields=['status', 'last_seen_at'])
        self.evaluate()
        alert.refresh_from_db()
        self.assertEqual(alert.status, EndpointAlert.STATUS_RESOLVED)

    def test_scheduler_keeps_policy_and_legacy_from_creating_duplicate_disk_alerts(self):
        options = {'offline_warning_hours': 1, 'offline_critical_hours': 24, 'disk_critical_free_percent': 10,
                   'disk_warning_free_percent': 15, 'uptime_warning_days': 15, 'uptime_critical_days': 30,
                   'stale_inventory_hours': 24}
        snapshot = self.snapshot(free=None)
        evaluate_all_alerts(options)
        self.assertFalse(self.endpoint.alerts.filter(alert_type__in=('disk_low', 'security_antivirus')).exists())
        snapshot.disks[0]['free_bytes'] = 1
        snapshot.save(update_fields=['disks'])
        evaluate_all_alerts(options)
        evaluate_all_alerts(options)
        self.assertEqual(self.endpoint.alerts.filter(alert_type='disk_low').count(), 1)

    def test_disabled_policy_preserves_occurrence_until_evidence_recovers(self):
        rule = AlertPolicy.objects.get(pk='disk-critical')
        self.rules = [rule]
        self.snapshot(free=1)
        self.evaluate()
        alert = self.endpoint.alerts.get()
        rule.enabled = False
        self.now += timedelta(minutes=1)
        self.snapshot(free=1)
        self.evaluate()
        alert.refresh_from_db()
        self.assertEqual(alert.status, EndpointAlert.STATUS_OPEN)
        self.assertFalse(alert.metadata['notify_visual'])
        self.now += timedelta(minutes=1)
        self.snapshot(free=20)
        self.evaluate()
        alert.refresh_from_db()
        self.assertEqual(alert.status, EndpointAlert.STATUS_RESOLVED)
        self.now += timedelta(minutes=1)
        self.snapshot(free=1)
        self.evaluate()
        self.assertEqual(self.endpoint.alerts.count(), 1)

    def test_third_party_antivirus_blocks_false_missing_defender_policy(self):
        rule = AlertPolicy.objects.get(pk='antivirus-critical')
        rule.enabled = True
        rule.antivirus_condition = 'either'
        self.rules = [rule]
        row = self.snapshot()
        row.defender_status = {'raw': {'state': 'not_present'}}
        row.raw_payload = {'collections': {'security': {
            'antivirus_products': [{'name': 'Bitdefender Endpoint Security Tools'}],
        }}}
        row.save(update_fields=['defender_status', 'raw_payload'])
        self.evaluate()
        self.assertFalse(self.endpoint.alerts.exists())
        row.raw_payload = {}
        row.installed_software = [{'name': 'Bitdefender Endpoint Security Tools'}]
        row.save(update_fields=['raw_payload', 'installed_software'])
        self.evaluate()
        self.assertFalse(self.endpoint.alerts.exists())
        row.installed_software = []
        row.save(update_fields=['installed_software'])
        self.evaluate()
        self.assertEqual(self.endpoint.alerts.get().severity, 'critical')

    def test_inventory_history_projection_matches_full_rows_and_preserves_inherited_times(self):
        rule = AlertPolicy.objects.get(pk='disk-critical')
        rule.duration_minutes = 10
        rule.max_age_minutes = 30
        rule.save(update_fields=['duration_minutes', 'max_age_minutes'])
        for age in range(31):
            at = self.now - timedelta(minutes=age)
            if age % 3 == 0:
                provenance = {
                    'snapshot_source': 'heartbeat',
                    'heartbeat_inventory': {'observed_fields': ['disks']},
                    'inventory_observations': {'disk': {'status': 'available'}},
                }
            elif age % 3 == 1:
                provenance = {
                    'snapshot_source': 'heartbeat',
                    'heartbeat_inventory': {'inherited': {'disks': {'collected_at': at.isoformat()}}},
                    'inventory_observations': {'disk': {'status': 'available'}},
                }
            else:
                provenance = {
                    'snapshot_source': 'collection',
                    'collections': {'disk': {'collected_at': at.isoformat()}},
                    'inventory_observations': {'disk': {'status': 'available'}},
                }
            row = InventorySnapshot.objects.create(
                machine=self.endpoint, hostname=self.endpoint.hostname, collected_at=at,
                disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': 1}],
                raw_payload={**provenance, 'padding': 'x' * 2000},
            )
            if age == 0:
                latest = row

        with patch('agents.alert_policy_engine.timezone.now', return_value=self.now):
            full_rows = list(self.endpoint.inventory_snapshots.filter(
                collected_at__lte=self.now).order_by('-collected_at', '-received_at')[:1441])
            projected_rows = _projected_inventory_rows(
                self.endpoint, [rule], latest=latest, now=self.now,
            )
            self.endpoint._alert_snapshot_count = 31
            short_history_rows = _projected_inventory_rows(
                self.endpoint, [rule], latest=latest, now=self.now,
            )
        self.assertEqual(len(projected_rows), 31)
        self.assertEqual(
            _inventory(rule, projected_rows, self.now),
            _inventory(rule, short_history_rows, self.now),
        )
        self.assertNotIn('padding', projected_rows[0].raw_payload)
        with CaptureQueriesContext(connection) as queries:
            _projected_inventory_rows(self.endpoint, [rule], latest=latest, now=self.now)
        projection_sql = next(query['sql'].lower() for query in queries
                              if 'agents_inventorysnapshot' in query['sql'])
        self.assertNotIn(' in (select ', projection_sql)
        self.assertEqual(
            _inventory(rule, full_rows, self.now),
            _inventory(rule, projected_rows, self.now),
        )
        baseline_current = _evidence(rule, self.endpoint, [], full_rows, [], self.now)
        with patch('agents.alert_policy_engine.timezone.now', return_value=self.now):
            optimized_firing, optimized_current = _decisions(
                self.endpoint, [rule], self.now, latest_snapshot=latest,
            )
        expected_firing = {}
        expected_current = {}
        for resource, readings in baseline_current.items():
            if not readings:
                continue
            key = f'{TYPES[rule.metric]}:{resource}' if resource else TYPES[rule.metric]
            expected_current[key, rule.pk] = readings[0], rule.recovery_threshold
            if rule.enabled and _breach(readings, rule.threshold, rule.duration_minutes):
                expected_firing.setdefault(key, (rule, resource, readings[0]))
        self.assertEqual(optimized_firing, expected_firing)
        self.assertEqual(optimized_current, expected_current)

    def test_latest_inventory_projection_limits_candidate_ids_before_jsonb_fields(self):
        rule = AlertPolicy.objects.get(pk='disk-critical')
        rule.max_age_minutes = 30
        rule.duration_minutes = 0
        rule.save(update_fields=['max_age_minutes', 'duration_minutes'])
        self.snapshot(free=5)

        with CaptureQueriesContext(connection) as queries:
            rows = _projected_inventory_rows(self.endpoint, [rule], latest=None, now=self.now)

        self.assertEqual(len(rows), 1)
        inventory_queries = [query['sql'] for query in queries if 'agents_inventorysnapshot' in query['sql']]
        self.assertEqual(len(inventory_queries), 1)
        sql = inventory_queries[0].lower()
        self.assertIn(' in (select ', sql)
        self.assertIn('limit 1', sql)
        candidate_subquery = sql[sql.index(' in (select '):]
        self.assertNotIn('raw_payload', candidate_subquery)

    def test_projection_preserves_truthy_unprojected_heartbeat_without_snapshot_source(self):
        rule = AlertPolicy.objects.get(pk='disk-critical')
        rule.max_age_minutes = 60
        rule.duration_minutes = 0
        rule.save(update_fields=['max_age_minutes', 'duration_minutes'])
        cases = (
            # A non-empty heartbeat with fields outside the projection still
            # makes _inventory_timestamp() take its heartbeat branch.
            {'heartbeat_inventory': {'observed_at': self.now.isoformat(), 'future_field': 'x'}},
            # An empty heartbeat remains false and therefore follows the
            # legacy collected_at fallback when snapshot_source is absent.
            {'heartbeat_inventory': {}},
            # Missing heartbeat and source also follows collected_at.
            {},
        )
        for raw_payload in cases:
            with self.subTest(raw_payload=raw_payload):
                InventorySnapshot.objects.all().delete()
                latest = InventorySnapshot.objects.create(
                    machine=self.endpoint, hostname=self.endpoint.hostname,
                    collected_at=self.now, received_at=self.now,
                    disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': 1}],
                    raw_payload=raw_payload,
                )
                with patch('agents.alert_policy_engine.timezone.now', return_value=self.now):
                    full_rows = list(self.endpoint.inventory_snapshots.filter(
                        collected_at__lte=self.now,
                    ).order_by('-collected_at', '-received_at')[:1441])
                    projected_rows = _projected_inventory_rows(
                        self.endpoint, [rule], latest=latest, now=self.now,
                    )
                expected_timestamp = _inventory_timestamp(rule, full_rows[0])
                if expected_timestamp is None or not (
                    self.now - expected_timestamp <= timedelta(minutes=rule.max_age_minutes)
                ):
                    self.assertEqual(projected_rows, [])
                else:
                    self.assertEqual(len(projected_rows), 1)
                    self.assertEqual(
                        expected_timestamp,
                        _inventory_timestamp(rule, projected_rows[0]),
                    )
                self.assertEqual(
                    _inventory(rule, full_rows, self.now),
                    _inventory(rule, projected_rows, self.now),
                )

    def test_fleet_evaluation_uses_one_snapshot_time_boundary(self):
        AlertPolicy.objects.update(enabled=False)
        rule = AlertPolicy.objects.get(pk='disk-critical')
        rule.enabled = True
        rule.threshold = 95
        rule.recovery_threshold = 90
        rule.duration_minutes = 0
        rule.max_age_minutes = 60
        rule.save(update_fields=['enabled', 'threshold', 'recovery_threshold', 'duration_minutes', 'max_age_minutes'])
        InventorySnapshot.objects.create(
            machine=self.endpoint, hostname=self.endpoint.hostname,
            collected_at=self.now, received_at=self.now,
            disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': 90}],
        )
        original_projection = _projected_inventory_rows
        inserted_future = False

        def insert_newer_snapshot(endpoint, metrics, *, latest, now):
            nonlocal inserted_future
            if endpoint.pk == self.endpoint.pk and not inserted_future:
                inserted_future = True
                future = self.now + timedelta(seconds=1)
                InventorySnapshot.objects.create(
                    machine=self.endpoint, hostname=self.endpoint.hostname,
                    collected_at=future, received_at=future,
                    disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': 0}],
                    raw_payload={'snapshot_source': 'collection'},
                )
            return original_projection(endpoint, metrics, latest=latest, now=now)

        options = {
            'offline_warning_hours': 1, 'offline_critical_hours': 24,
            'disk_critical_free_percent': 10, 'disk_warning_free_percent': 15,
            'uptime_warning_days': 15, 'uptime_critical_days': 30,
            'stale_inventory_hours': 24,
        }
        with patch('agents.alerting.timezone.now', return_value=self.now), patch(
            'agents.alert_policy_engine._projected_inventory_rows', side_effect=insert_newer_snapshot,
        ):
            result = evaluate_all_alerts(options, dry_run=True)
        self.assertTrue(inserted_future)
        self.assertEqual(result.endpoints_evaluated, 1)
        self.assertEqual(result.created, 0)

    def test_inventory_rules_without_current_fresh_evidence_do_not_load_history(self):
        rule = AlertPolicy.objects.get(pk='disk-critical')
        rule.max_age_minutes = 30
        rule.duration_minutes = 10
        rule.save(update_fields=['max_age_minutes', 'duration_minutes'])
        for age in (60, 120, 180):
            self.snapshot(age=age, free=1)

        with patch('agents.alert_policy_engine.timezone.now', return_value=self.now):
            firing, current = _decisions(self.endpoint, [rule], self.now)
        self.assertEqual(firing, {})
        self.assertEqual(current, {})

    def test_non_inventory_policy_does_not_query_inventory_snapshots(self):
        rule = AlertPolicy.objects.get(pk='offline-warning')
        with self.assertNumQueries(0):
            with patch('agents.alert_policy_engine.timezone.now', return_value=self.now):
                _decisions(self.endpoint, [rule], self.now)

    def test_fleet_evaluation_batches_latest_snapshot_reads(self):
        AlertPolicy.objects.update(enabled=False)
        endpoints = [AgentMachine.objects.create(
            hostname=f'batch-{index}', agent_token_hash=f'{index:064x}',
            status=AgentMachine.STATUS_ONLINE, last_seen_at=self.now,
        ) for index in range(20)]
        InventorySnapshot.objects.bulk_create([InventorySnapshot(
            machine=endpoint, hostname=endpoint.hostname, collected_at=self.now,
            received_at=self.now, disks=[{'name': 'C:', 'size_bytes': 100, 'free_bytes': 90}],
            defender_status={'enabled': True, 'real_time_protection_enabled': True},
            uptime_seconds=3600, memory_total_bytes=16 * 1024 ** 3, installed_software=[],
        ) for endpoint in endpoints])
        options = {
            'offline_warning_hours': 1, 'offline_critical_hours': 24,
            'disk_warning_free_percent': 15, 'disk_critical_free_percent': 10,
            'uptime_warning_days': 15, 'uptime_critical_days': 30,
            'stale_inventory_hours': 24,
        }
        with CaptureQueriesContext(connection) as queries:
            result = evaluate_all_alerts(options, dry_run=True)
        self.assertEqual(result.endpoints_evaluated, 21)
        snapshot_counts = next(query for query in queries
                               if 'COUNT(' in query['sql'].upper()
                               and 'agents_inventorysnapshot' in query['sql'].lower())
        snapshot_reads = [query for query in queries
                          if 'FROM "agents_inventorysnapshot"' in query['sql']
                          and 'COUNT(' not in query['sql'].upper()]
        self.assertEqual(len(snapshot_reads), 2)
        latest_id_lookup, selected_model_hydration = snapshot_reads
        self.assertNotIn('RAW_PAYLOAD', snapshot_counts['sql'].upper())
        self.assertIn('LIMIT 1', latest_id_lookup['sql'].upper())
        self.assertNotIn('ROW_NUMBER', latest_id_lookup['sql'].upper())
        self.assertIn(' IN ', selected_model_hydration['sql'].upper())


class NocFragmentTests(TestCase):
    def test_fragment_shares_permissions_and_excludes_inactive_endpoints(self):
        user = get_user_model().objects.create_user('restricted', is_staff=True)
        self.client.force_login(user)
        url = reverse('noc')
        self.assertEqual(self.client.get(url, {'fragment': '1'}).status_code, 403)
        admin = get_user_model().objects.create_superuser('noc-admin')
        self.client.force_login(admin)
        self.assertContains(self.client.get(url), 'data-noc-content')
        archived = AgentMachine.objects.create(
            hostname='archived-only', is_active=False, agent_token_hash='b' * 64,
            status=AgentMachine.STATUS_OFFLINE,
        )
        archived.alerts.create(alert_type='disk_low', severity='critical', title='archived-only', description='old')
        active = AgentMachine.objects.create(hostname='active-real', agent_token_hash='c' * 64)
        alert = active.alerts.create(alert_type='disk_low', severity='critical', title='Real', description='real')
        result = self.client.get(url, {'fragment': '1', 'mock': '1'})
        self.assertEqual(result.status_code, 200)
        self.assertIn('active-real', result.json()['html'])
        self.assertIn('Espaço livre desconhecido', result.json()['html'])
        self.assertNotIn('archived-only', result.json()['html'])
        self.assertIn('no-store', result.headers['Cache-Control'])
        alert.source = 'alert_policy'
        alert.save(update_fields=['source'])
        self.client.force_login(user)
        self.assertEqual(self.client.post(reverse('alert-acknowledge', args=[alert.pk])).status_code, 403)
